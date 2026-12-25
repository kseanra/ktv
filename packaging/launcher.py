"""What the installed Karaoken app runs (macOS .app and Windows Start menu).

Starts the server inside this process, opens the TV page in the browser, and
shows a small window with the phone address and a Quit button. build.py copies
this file next to app/ and static/ in the installed program.

    launcher.py               the app
    launcher.py --self-test   check every bundled part without internet, then exit
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent      # .../karaoken  (app/, static/, this file)
BASE = HERE.parent                          # also holds python/ and models/
MAC, WIN = sys.platform == "darwin", sys.platform == "win32"
PORTS = range(8000, 8010)


def user_folder() -> Path:
    """Where songs and settings go: the program's own folder is read-only."""
    if MAC:
        return Path.home() / "Library" / "Application Support" / "Karaoken"
    if WIN:
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Karaoken"
    return Path.home() / ".local" / "share" / "karaoken"


def set_up() -> Path:
    """Point the app at its bundled parts. Must run before app.* is imported.
    Settings the user made themselves (KARAOKE_* variables) win."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    python = BASE / "python"
    # Deno (for yt-dlp) is found through PATH; ffmpeg comes with imageio-ffmpeg.
    os.environ["PATH"] = str(python / ("Scripts" if WIN else "bin")) + os.pathsep + os.environ.get("PATH", "")
    os.environ.setdefault("KARAOKE_DATA", str(user_folder()))
    os.environ.setdefault("KARAOKE_BUNDLED_MODELS", str(BASE / "models"))
    os.environ.setdefault("KARAOKE_DEVICE", "cpu")      # like run.bat and run.sh
    data = Path(os.environ["KARAOKE_DATA"])
    data.mkdir(parents=True, exist_ok=True)
    if WIN:
        # The app has no console, so Windows would flash one open for every
        # ffmpeg / Deno run. Start them all without a window.
        original = subprocess.Popen.__init__

        def quiet(self, *args, **kw):
            if len(args) < 14:                          # creationflags not given by position
                kw["creationflags"] = kw.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
            original(self, *args, **kw)
        subprocess.Popen.__init__ = quiet
    return data


def log_to_file(data: Path) -> Path:
    path = data / "karaoken.log"
    if path.exists() and path.stat().st_size > 5_000_000:
        path.replace(data / "karaoken.old.log")
    sys.stdout = sys.stderr = open(path, "a", encoding="utf-8", buffering=1)
    return path


def is_karaoken(port: int) -> bool:
    try:
        no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with no_proxy.open(f"http://127.0.0.1:{port}/", timeout=2) as r:
            return b"<title>Karaoken</title>" in r.read(4000)
    except Exception:  # noqa: BLE001
        return False


def port_free(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return False
    with socket.socket() as s:
        if not WIN:                 # on Windows this option would allow sharing a used port
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def open_path(target: str):
    if MAC:
        subprocess.Popen(["/usr/bin/open", target])
    elif WIN:
        os.startfile(target)
    else:
        import webbrowser
        webbrowser.open(target)


class Server(threading.Thread):
    """The web server. In a thread, because macOS needs windows on the main one."""

    def __init__(self, port: int):
        super().__init__(daemon=True)
        self.port, self.server, self.error, self.phone_url = port, None, None, ""

    def run(self):
        try:
            import uvicorn
            from app.server import app, lan_ip
            self.phone_url = f"http://{lan_ip()}:{self.port}"
            self.server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=self.port))
            self.server.run()
            if not self.server.started:
                self.error = "the server could not start"
        except BaseException as e:  # noqa: BLE001  (uvicorn raises SystemExit when the port is taken)
            import traceback
            traceback.print_exc()
            self.error = str(e) or type(e).__name__

    @property
    def ready(self) -> bool:
        return bool(self.server and self.server.started)

    def stop(self):
        if self.server:
            self.server.should_exit = True
            self.join(3)


def run_app():
    data = set_up()
    log_file = log_to_file(data)
    # Opened a second time: show the running one instead of starting another.
    for port in PORTS:
        if is_karaoken(port):
            open_path(f"http://localhost:{port}")
            return
    port = next((p for p in PORTS if port_free(p)), PORTS[0])
    url = f"http://localhost:{port}"
    if WIN:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Karaoken")
        ctypes.windll.shcore.SetProcessDpiAwareness(1)

    import tkinter as tk
    from tkinter import messagebox, ttk
    root = tk.Tk(className="Karaoken")
    root.title("Karaoken")
    root.resizable(False, False)
    icon = HERE / "icon.png"
    if icon.exists() and not MAC:           # macOS takes it from the .app
        root.iconphoto(True, tk.PhotoImage(file=str(icon)))
    box = ttk.Frame(root, padding=24)
    box.pack(fill="both", expand=True)
    title = ttk.Label(box, text="Starting Karaoken…", font=("TkDefaultFont", 18, "bold"))
    title.pack(anchor="w")
    info = ttk.Label(box, text="This can take a minute the first time.", justify="left", wraplength=400)
    info.pack(anchor="w", pady=(8, 18))
    buttons = ttk.Frame(box)
    buttons.pack(fill="x")
    open_button = ttk.Button(buttons, text="Open Karaoken", command=lambda: open_path(url), state="disabled")
    open_button.pack(side="left")
    ttk.Button(buttons, text="Songs folder", command=lambda: open_path(str(data))).pack(side="left", padx=8)

    server = Server(port)

    def leave(ask=True):
        if ask and server.ready and not messagebox.askokcancel(
                "Quit Karaoken?", "The TV and phones will stop working until you open Karaoken again."):
            return
        root.withdraw()
        root.update()
        server.stop()
        os._exit(0)             # a song still being processed must not keep the app alive

    ttk.Button(buttons, text="Quit", command=leave).pack(side="right", padx=(40, 0))
    root.protocol("WM_DELETE_WINDOW", leave)
    if MAC:
        root.createcommand("::tk::mac::Quit", leave)
        root.createcommand("::tk::mac::ReopenApplication", root.deiconify)

    def check():
        if server.ready:
            title["text"] = "Karaoken is running"
            info["text"] = (f"On this computer:  {url}\nOn phones (same Wi-Fi):  {server.phone_url}\n\n"
                            "Keep this window open while you sing.")
            open_button["state"] = "normal"
            open_path(url)
        elif server.error:
            title["text"] = "Karaoken could not start"
            info["text"] = f"{server.error}\n\nDetails are in {log_file}"
        else:
            root.after(200, check)

    server.start()
    root.after(200, check)
    root.mainloop()


def self_test() -> int:
    """Use every bundled part once. Models must come from the package, so
    downloads are switched off."""
    os.environ["HF_HUB_OFFLINE"] = "1"
    set_up()
    import numpy as np

    def no_download(url, *_a, **_k):
        raise RuntimeError(f"tried to download {url}")
    urllib.request.urlretrieve = no_download
    failed = 0

    def check(name, fn):
        nonlocal failed
        t = time.time()
        try:
            print(f"ok    {name}: {fn()}  ({time.time() - t:.1f} s)", flush=True)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {name}: {type(e).__name__}: {e}", flush=True)

    from app import config, pipeline, voices

    def inside(path) -> str:
        if BASE.resolve() not in Path(path).resolve().parents:
            raise RuntimeError(f"not the bundled one: {path}")
        return str(path)

    def deno():
        import shutil
        inside(shutil.which("deno") or "missing")
        version = pipeline.check_js_runtime()
        if not version or "deno" not in version.lower():
            raise RuntimeError(f"yt-dlp found {version}")
        return version

    p = pipeline.make_pipeline()
    sr = 44100
    t = np.arange(sr * 8) / sr
    tone = (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)

    def separate():
        vocals, music = p.separator().separate(np.stack([tone, tone]))
        if vocals.shape != (2, len(tone)) or not np.isfinite(vocals).all() or not np.isfinite(music).all():
            raise RuntimeError("bad output")
        return p.separator().name

    def whisper(spec):
        inside(pipeline.resolve_whisper_model(spec))
        list(p.whisper(spec).transcribe(tone[::3], language="zh", word_timestamps=True, vad_filter=True)[0])
        list(p.whisper(spec).transcribe(tone[::3], language="zh", word_timestamps=True)[0])
        return spec

    def server():
        port = next(q for q in range(8100, 8200) if port_free(q))
        s = Server(port)
        s.start()
        end = time.time() + 90
        while not s.ready and not s.error and time.time() < end:
            time.sleep(0.2)
        if not is_karaoken(port):
            raise RuntimeError(s.error or "no answer")
        s.stop()
        return "page loads"

    def window():
        import tkinter
        return f"Tk {tkinter.TkVersion}"

    check("window toolkit", window)
    check("ffmpeg", lambda: inside(pipeline.check_ffmpeg_for_ytdlp()))
    check("Deno for YouTube", deno)
    check("vocal removal", separate)
    check("lyrics", lambda: whisper(config.WHISPER_MODEL))
    check("Cantonese lyrics", lambda: whisper(config.WHISPER_MODEL_CANTONESE))
    check("duet voices", lambda: voices.embed(voices._embedder(config.MODELS_DIR), tone[::3]).shape)
    check("server", server)
    if WIN:
        def runtime():
            # A clean Windows has no Visual C++ runtime: it must be ours.
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.GetModuleHandleW.restype = wintypes.HMODULE
            k.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
            found = []
            for dll in ("msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
                h = k.GetModuleHandleW(dll)
                if h:
                    buf = ctypes.create_unicode_buffer(1024)
                    k.GetModuleFileNameW(h, buf, 1024)
                    found.append(inside(buf.value))
            return ", ".join(Path(f).name for f in found)
        check("Visual C++ runtime", runtime)
    print("everything works" if not failed else f"{failed} part(s) failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    # The guard matters: OpenVINO starts a helper process that imports this file.
    if "--self-test" in sys.argv:
        code = self_test()
        sys.stdout.flush()
        os._exit(code)
    run_app()
