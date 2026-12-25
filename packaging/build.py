"""Build the Karaoken installer for the computer this runs on.

    python packaging/build.py [--version 1.2.3]

macOS   -> dist/Karaoken-<version>-Mac-<Intel|AppleSilicon>.dmg
Windows -> dist/Karaoken-<version>-Windows-Setup.exe

Needs uv (https://docs.astral.sh/uv/), plus the Xcode command line tools on a
Mac or Inno Setup 6 on Windows. The people who install the result need nothing.

The package holds a private Python with every library, ffmpeg and Deno, and the
AI models, so nothing is installed or downloaded on the user's computer.
"""
from __future__ import annotations

import argparse
import os
import platform
import plistlib
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "packaging"
BUILD, DIST = ROOT / "build", ROOT / "dist"
MAC, WIN = sys.platform == "darwin", sys.platform == "win32"
PYTHON = "3.12"             # newest Python that every library supports on Intel Macs
MACOS_MIN = "12.0"          # the last macOS for 2015 MacBook Pros


def run(*cmd, **kw):
    print("+", *cmd, flush=True)
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def add_python(base: Path) -> Path:
    """A movable Python (python-build-standalone, through uv) with all libraries."""
    run("uv", "python", "install", PYTHON, "--install-dir", BUILD / "python-download", "--no-bin", "--no-config")
    found = [p for p in (BUILD / "python-download").glob(f"cpython-{PYTHON}*") if p.is_dir() and not p.is_symlink()]
    home = base / "python"
    shutil.copytree(max(found, key=lambda p: p.stat().st_mtime), home, symlinks=True)
    exe = home / ("python.exe" if WIN else "bin/python3")
    for mark in home.rglob("EXTERNALLY-MANAGED"):
        mark.unlink()

    # Demucs (and PyTorch, 2-3 GB) stays out: it is optional, and on Intel Macs
    # it crashes next to Whisper. The default vocal remover doesn't need it.
    wanted = [line for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
              if not line.startswith("demucs")]
    wanted += ["numpy>=2", "deno"]
    if WIN:
        wanted.append("msvc-runtime")       # Visual C++ runtime, missing on a clean Windows
    (BUILD / "requirements.txt").write_text("\n".join(wanted), encoding="utf-8")
    env = dict(os.environ)
    target = []
    if MAC:
        # Choose libraries for the oldest macOS we support, not for this Mac's.
        env["MACOSX_DEPLOYMENT_TARGET"] = MACOS_MIN
        target = ["--python-platform", {"arm64": "aarch64"}.get(platform.machine(), "x86_64") + "-apple-darwin"]
    run("uv", "pip", "install", "--python", exe, *target, "--link-mode", "copy",
        # Ready-made libraries only; opencc is pure Python, published as source.
        "--only-binary", ":all:", "--no-binary", "opencc-python-reimplemented", "-r", BUILD / "requirements.txt", env=env)

    for junk in [*home.rglob("__pycache__"), *home.glob("lib/python3*/test"), home / "Lib" / "test"]:
        shutil.rmtree(junk, ignore_errors=True)
    return exe


def add_models(base: Path, exe: Path):
    """The models the app uses by default, fetched with the app's own code."""
    code = """
import shutil, sys
from pathlib import Path
from app import config, pipeline, separators, voices
from faster_whisper.utils import download_model
models = Path(sys.argv[1])
separators.ensure_mdx_model(config.MDX_MODEL, models)
voices.embedding_model(models)
download_model(config.WHISPER_MODEL, output_dir=str(models / config.bundled_name(config.WHISPER_MODEL)))
spec = config.WHISPER_MODEL_CANTONESE
cantonese = models / config.bundled_name(spec)
shutil.copytree(pipeline.resolve_whisper_model(spec), cantonese)
if not (cantonese / "tokenizer.json").exists():
    # Without this file faster-whisper downloads it. All multilingual Whisper
    # models of this size share one.
    shutil.copy(models / config.bundled_name(config.WHISPER_MODEL) / "tokenizer.json", cantonese)
for f in sorted(models.rglob("*")):
    if f.is_file():
        print(f"{f.stat().st_size / 1e6:8.1f} MB  {f.relative_to(models)}")
"""
    models = base / "models"
    models.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("KARAOKE_")}
    env["KARAOKE_DATA"] = str(BUILD / "data")
    run(exe, "-c", code, models, cwd=ROOT, env=env)
    for cache in models.rglob(".cache"):
        shutil.rmtree(cache, ignore_errors=True)


def assemble(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    program = base / "karaoken"
    ignore = shutil.ignore_patterns("__pycache__", ".DS_Store")
    shutil.copytree(ROOT / "app", program / "app", ignore=ignore)
    shutil.copytree(ROOT / "static", program / "static", ignore=ignore)
    shutil.copy(HERE / "launcher.py", program)
    shutil.copy(HERE / "icons" / "icon.png", program)
    shutil.copy(HERE / "icons" / "icon.ico", program)
    shutil.copy(HERE / "THIRD-PARTY.txt", base)
    exe = add_python(base)
    add_models(base, exe)
    # Compile now: the installed files are read-only. "unchecked" because
    # installers don't keep exact file times.
    subprocess.run([str(exe), "-m", "compileall", "-q", "-j", "0", "--invalidation-mode", "unchecked-hash",
                    str(base / "python"), str(program)], stdout=subprocess.DEVNULL)


# ------------------------------------------------------------------- macOS
def macos_needed(path: Path) -> list[tuple[int, int]]:
    """Oldest macOS each part of a Mach-O file runs on ([] = not Mach-O)."""
    data = path.read_bytes()
    starts = []
    if data[:4] == b"\xca\xfe\xba\xbe" and len(data) > 8:          # universal file
        n = struct.unpack(">I", data[4:8])[0]
        if n < 10:                                                  # (else a Java class)
            want = 0x0100000C if platform.machine() == "arm64" else 0x01000007
            for i in range(n):
                cpu, _, offset, _, _ = struct.unpack(">5I", data[8 + i * 20:28 + i * 20])
                if cpu == want:
                    starts.append(offset)
    elif data[:4] == b"\xcf\xfa\xed\xfe":
        starts.append(0)
    found = []
    for start in starts:
        count = struct.unpack("<I", data[start + 16:start + 20])[0]
        at = start + 32
        for _ in range(count):
            cmd, size = struct.unpack("<2I", data[at:at + 8])
            if cmd in (0x32, 0x24):                                 # LC_BUILD_VERSION / LC_VERSION_MIN_MACOSX
                v = struct.unpack("<I", data[at + (12 if cmd == 0x32 else 8):][:4])[0]
                found.append((v >> 16, (v >> 8) & 255))
            at += size
    return found


def check_macos_version(app: Path):
    limit = tuple(int(x) for x in MACOS_MIN.split("."))
    bad = []
    for f in app.rglob("*"):
        if f.is_file() and not f.is_symlink() and f.suffix not in (".py", ".pyc", ".onnx"):
            with f.open("rb") as h:
                if h.read(4) not in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
                    continue
            bad += [f"{f.relative_to(app)} needs macOS {a}.{b}" for a, b in macos_needed(f) if (a, b) > limit]
    if bad:
        raise SystemExit(f"these parts don't run on macOS {MACOS_MIN}:\n  " + "\n  ".join(bad))
    print(f"all programs and libraries run on macOS {MACOS_MIN} or newer")


def build_mac(version: str) -> Path:
    folder = BUILD / "dmg"
    app = folder / "Karaoken.app"
    contents, resources = app / "Contents", app / "Contents" / "Resources"
    assemble(resources)
    shutil.copy(HERE / "icons" / "icon.icns", resources)
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleName": "Karaoken", "CFBundleDisplayName": "Karaoken",
        "CFBundleIdentifier": "io.github.kseanra.karaoken",
        "CFBundleExecutable": "Karaoken", "CFBundleIconFile": "icon", "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version, "CFBundleVersion": version,
        "LSMinimumSystemVersion": MACOS_MIN, "NSHighResolutionCapable": True,
        "LSAppNapIsDisabled": True,         # keep serving phones while in the background
    }))

    python = resources / "python"
    library = python / "lib" / f"libpython{PYTHON}.dylib"
    (contents / "MacOS").mkdir()
    main = contents / "MacOS" / "Karaoken"
    run("clang", "-O2", "-Wall", f"-mmacosx-version-min={MACOS_MIN}", HERE / "mac" / "main.c", "-o", main,
        "-I", python / "include" / f"python{PYTHON}", library,
        "-Wl,-rpath,@executable_path/../Resources/python/lib")
    built_in = subprocess.run(["otool", "-D", str(library)], capture_output=True, text=True, check=True)
    run("install_name_tool", "-change", built_in.stdout.split()[-1], f"@rpath/{library.name}", main)
    check_macos_version(app)
    # "-" = signed without an Apple certificate (Apple Silicon refuses unsigned
    # programs). macOS asks for confirmation the first time, see the README.
    run("codesign", "--force", "--sign", "-", app)
    run("codesign", "--verify", app)

    (folder / "Applications").symlink_to("/Applications")
    chip = "AppleSilicon" if platform.machine() == "arm64" else "Intel"
    dmg = DIST / f"Karaoken-{version}-Mac-{chip}.dmg"
    for attempt in range(4):                # hdiutil sometimes fails with "Resource busy"
        try:
            run("hdiutil", "create", "-volname", "Karaoken", "-srcfolder", folder, "-ov", "-format", "UDZO", dmg)
            break
        except subprocess.CalledProcessError:
            if attempt == 3:
                raise
            time.sleep(10)
    return dmg


# ----------------------------------------------------------------- Windows
def build_windows(version: str) -> Path:
    base = BUILD / "windows"
    assemble(base)
    iscc = shutil.which("iscc") or next(
        (str(p) for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if os.environ.get(v)
         for p in Path(os.environ[v]).glob("**/Inno Setup 6/ISCC.exe" if v == "LOCALAPPDATA" else "Inno Setup 6/ISCC.exe")),
        None)
    if not iscc:
        raise SystemExit("Inno Setup 6 not found: winget install JRSoftware.InnoSetup")
    run(iscc, "/Qp", f"/DAppVersion={version}", f"/DSourceDir={base}", f"/DOutputDir={DIST}",
        HERE / "windows" / "karaoken.iss")
    return DIST / f"Karaoken-{version}-Windows-Setup.exe"


def main():
    ap = argparse.ArgumentParser(description="Build the Karaoken installer for this computer.")
    ap.add_argument("--version", default="0.0.0", help="numbers and dots, e.g. 1.2.3")
    version = ap.parse_args().version
    if not all(part.isdigit() for part in version.split(".")):
        ap.error("--version must be numbers and dots, e.g. 1.2.3")
    if not (MAC or WIN):
        raise SystemExit("run this on a Mac or on Windows: each installer is built on its own system")
    if not shutil.which("uv"):
        raise SystemExit("uv not found: https://docs.astral.sh/uv/getting-started/installation/")
    shutil.rmtree(BUILD, ignore_errors=True)
    BUILD.mkdir()
    DIST.mkdir(exist_ok=True)
    out = build_mac(version) if MAC else build_windows(version)
    print(f"\n{out}  ({out.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
