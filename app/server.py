"""Web server: one shared room with a playlist, plus the processing API.

Open http://<this-pc>:8000 on the TV/PC (player) and
http://<this-pc>:8000/?remote on phones (add songs only).
"""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import io
import json
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config
from . import catalog, lyrics_sync, melody, topsongs
from .jobs import JobManager, _read_json
from .pipeline import check_ffmpeg_for_ytdlp, check_js_runtime, extract_video_id, make_pipeline, search_youtube

# If a native library ever crashes the process (e.g. "segmentation fault"),
# print where it happened instead of exiting silently. Not on Windows: there it
# also prints errors that libraries trigger and handle on purpose, which would
# look like crashes but aren't.
if sys.platform != "win32":
    faulthandler.enable()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("karaoke")

manager = JobManager(make_pipeline(), config.DATA_DIR, config.DOWNLOAD_WORKERS, config.MODEL_WORKERS)
playlist: list[dict] = []      # [{"video_id", "singer"}]; playlist[0] is now playing
# Names of the people who joined from a phone (QR code), first one first. The TV
# shows its home screen (name + QR code) until someone joins or a song is added.
members: list[str] = []
# Player settings shared by the TV and every phone. "rev" goes up on each change
# so a page can ignore a stale poll that was sent before its own change landed.
player = {"mode": "inst", "show_lyrics": True, "fullscreen": False, "paused": False,
          "lyrics_scale": 1.2,
          "volume": 100,            # music volume on the TV, 0-100 (% of the device's own volume)
          "muted": False,
          "scoring": False,         # singing score on the TV (needs the TV page on this PC: localhost)
          "score_level": "normal",  # easy | normal | hard
          "score_note": "",         # scoring problem reported by the TV (e.g. no microphone)
          "last_score": None,       # {"title", "score", "grade", "singer"} of the last scored song
          "started": False,         # TV player started (Start on the TV, or from a phone)
          "sound_blocked": False,   # TV browser blocks sound until someone clicks on the TV
          "key": 0,                 # key change of the song on the TV, in semitones; 0 again for each song
          "key_ok": None,           # can the TV change the key? None = the TV hasn't said (its speed test)
          "restart": 0,             # counts restarts: the TV replays the song when it changes
          "rev": 0}   # mode: "inst" (backing) | "orig"


# Volume and mute are remembered between server restarts (data/player.json).
_PLAYER_FILE = config.DATA_DIR / "player.json"


def _load_player_prefs():
    try:
        saved = json.loads(_PLAYER_FILE.read_text(encoding="utf-8"))
        player["volume"] = int(min(100, max(0, saved.get("volume", 100))))
        player["muted"] = bool(saved.get("muted", False))
        player["scoring"] = bool(saved.get("scoring", False))
        if saved.get("score_level") in ("easy", "normal", "hard"):
            player["score_level"] = saved["score_level"]
    except Exception:  # noqa: BLE001  (no file yet, or unreadable: keep the defaults)
        pass


def _save_player_prefs():
    try:
        _PLAYER_FILE.parent.mkdir(parents=True, exist_ok=True)
        keep = {k: player[k] for k in ("volume", "muted", "scoring", "score_level")}
        _PLAYER_FILE.write_text(json.dumps(keep), encoding="utf-8")
    except OSError as e:
        log.warning("could not save the volume: %s", e)


_load_player_prefs()


MAX_KEY = 6                    # semitones up or down; further sounds unnatural
_on_tv: dict | None = None     # the playlist entry that is playing now


def reprioritize():
    """Position in the playlist = processing priority. The song playing now
    (and the next one) are always processed first. Called after every change
    to the playlist, so a new song on the TV is noticed here too: it starts in
    its own key."""
    global _on_tv
    now = playlist[0] if playlist else None
    if now is not _on_tv:              # the entry, not the video: a song can be queued twice in a row
        _on_tv = now
        if player["key"]:
            player["key"] = 0
            player["rev"] += 1
    for i, item in enumerate(playlist):
        manager.set_priority(item["video_id"], i)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("karaoke prototype v3 | mode: %s | data: %s", "MOCK" if config.MOCK else "REAL", config.DATA_DIR)
    try:
        if config.MOCK:
            raise StopIteration
        log.info("ffmpeg check OK, yt-dlp can merge video+audio using: %s", check_ffmpeg_for_ytdlp())
    except StopIteration:
        pass
    except Exception as e:  # noqa: BLE001
        log.error("ffmpeg check FAILED: %s  (downloads will fail until this is fixed)", e)
    if not config.MOCK:
        # Separate from the ffmpeg check, so a problem here is reported as itself.
        try:
            rt = check_js_runtime()
            if rt:
                log.info("JavaScript runtime for YouTube: %s", rt)
            else:
                log.warning("no JavaScript runtime found (Deno, Node.js, QuickJS or Bun): YouTube downloads "
                            "may fail or miss formats. macOS/Linux: curl -fsSL https://deno.land/install.sh | sh  "
                            "Windows: winget install DenoLand.Deno")
        except Exception as e:  # noqa: BLE001
            log.warning("could not check for a JavaScript runtime: %s", e)
    await manager.start()
    live_task = asyncio.create_task(_live_loop())
    if not config.MOCK:
        # Load the vocal separator in the background so the first song doesn't wait for it.
        async def preload():
            try:
                await asyncio.get_running_loop().run_in_executor(manager.model_pool, manager.pipeline.separator)
            except Exception as e:  # noqa: BLE001
                log.error("could not load vocal separator: %s", e)
        asyncio.create_task(preload())
    yield
    live_task.cancel()
    await manager.stop()


app = FastAPI(title="Karaoken", lifespan=lifespan)


# ---- live updates: the state is pushed to every page over a WebSocket ----
# Each page (TV and phones) opens /ws and gets the full state (same as
# GET /api/state) whenever it changes, instead of asking every second. One
# background loop builds the state for all pages: right after any change made
# through the API, and twice a second to catch changes made in the background
# (job progress, lyrics found online). It is only sent when it differs from
# the last one. Pages fall back to polling /api/state if the socket drops.
_live_clients: set[WebSocket] = set()
_live_changed: asyncio.Event | None = None
_live_last = ""            # the state last sent, as JSON
_LIVE_CHECK = 0.5          # seconds between background checks
_LIVE_PING = 10            # seconds: send "ping" when nothing changed, so pages can spot a dead link


def notify_change():
    """Push the state to every page now (call from the server's event loop)."""
    if _live_changed is not None:
        _live_changed.set()


def _state_json() -> str:
    return json.dumps(jsonable_encoder(state()), ensure_ascii=False, separators=(",", ":"))


async def _live_send(ws: WebSocket, text: str):
    try:
        await asyncio.wait_for(ws.send_text(text), timeout=5)
    except Exception:  # noqa: BLE001  (gone or stuck: drop it, the page reconnects)
        _live_clients.discard(ws)
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass


async def _live_loop():
    global _live_changed, _live_last
    _live_changed = asyncio.Event()
    last_sent = time.monotonic()
    while True:
        try:
            try:
                await asyncio.wait_for(_live_changed.wait(), timeout=_LIVE_CHECK)
            except asyncio.TimeoutError:
                pass
            _live_changed.clear()
            if not _live_clients:
                _live_last = ""
                continue
            text = _state_json()
            if text != _live_last:
                _live_last = text
            elif time.monotonic() - last_sent >= _LIVE_PING:
                text = "ping"
            else:
                continue
            last_sent = time.monotonic()
            await asyncio.gather(*(_live_send(ws, text) for ws in list(_live_clients)))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  (never let the loop die)
            log.warning("live update failed: %s", e)
            await asyncio.sleep(1)


class _NotifyOnChange:
    """After every API call that changes something (POST / PUT / DELETE under
    /api), push the new state to all pages at once. Plain ASGI, so the media
    files (video streaming) pass straight through."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") in ("GET", "HEAD", "OPTIONS") \
                or not scope.get("path", "").startswith("/api/"):
            return await self.app(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            notify_change()


app.add_middleware(_NotifyOnChange)


@app.websocket("/ws")
async def live(ws: WebSocket):
    global _live_last
    await ws.accept()
    _live_clients.add(ws)
    try:
        text = _state_json()
        if not _live_last:
            _live_last = text                 # first page: the loop needn't send it again
        await ws.send_text(text)              # the current state right away
        while True:
            await ws.receive_text()           # pages send nothing; this just waits for the close
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001  (connection lost mid-send)
        pass
    finally:
        _live_clients.discard(ws)
config.DATA_DIR.mkdir(parents=True, exist_ok=True)
# Serves video.mp4 / instrumental.mp3 / lyrics.json (with Range support for seeking).
app.mount("/media", StaticFiles(directory=config.DATA_DIR), name="media")


class AddSong(BaseModel):
    url: str
    language: str | None = None   # e.g. "yue", "zh", "en", "ja", "ko"; empty = auto
    singer: str | None = None
    skip_lyrics: bool = False     # True = only remove vocals (faster), no lyrics
    duet: bool = False            # male + female duet: tag lyric lines M / F
    lyrics_query: str | None = None  # song name (+ singer) to look the lyrics up by
    redo_lyrics: bool = False     # song processed before: redo its lyrics with these options
    as_is: bool = False           # song in the library: add it as it is, nothing processed again


class PlayerUpdate(BaseModel):
    mode: str | None = None          # "inst" = backing track, "orig" = original vocals
    show_lyrics: bool | None = None
    fullscreen: bool | None = None   # TV video fills the whole screen
    paused: bool | None = None       # pause / resume the song on the TV
    lyrics_scale: float | None = None  # lyrics size on the TV, 1.0 = standard (0.5 - 3.0)
    volume: int | None = None          # music volume on the TV, 0 - 100
    muted: bool | None = None          # music muted on the TV
    scoring: bool | None = None        # singing score on / off
    score_level: str | None = None     # easy | normal | hard
    score_note: str | None = None      # reported by the TV
    started: bool | None = None        # start the TV player (or, from the TV, reset on load)
    sound_blocked: bool | None = None  # reported by the TV
    key: int | None = None             # key change of this song in semitones, -6 to 6
    key_ok: bool | None = None         # reported by the TV: fast enough to change the key
    key_note: str | None = None        # reported with key_ok, for the log
    restart: bool | None = None        # play the current song again from the start


class Process(BaseModel):
    url: str
    language: str | None = None
    priority: int = 10
    skip_lyrics: bool = False
    duet: bool = False


def _usable_ip(ip: str) -> bool:
    # Not loopback, not "no address" and not a link-local 169.254.x.x (a
    # network adapter that got no address from the router).
    return bool(ip) and not ip.startswith(("127.", "0.", "169.254."))


def lan_ip() -> str:
    """This computer's address on the local network, for the QR code phones
    scan. Works the same on macOS and Windows: ask the OS which local address
    it would use to reach another address (connecting a UDP socket sends no
    packets, and works without internet as long as the router gives a route).
    Falls back to the addresses of this computer's name, which on a Mac is
    often only 127.0.0.1."""
    for target in ("10.255.255.255", "192.168.255.255", "172.31.255.255", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 1))
                ip = s.getsockname()[0]
            if _usable_ip(ip):
                return ip
        except OSError:
            continue
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if _usable_ip(ip):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def join_url(request: Request) -> str:
    """Address phones should open. The TV page is often opened as localhost,
    which only works on this computer, so use the network address instead."""
    if config.PUBLIC_URL:
        return config.PUBLIC_URL
    host, port = request.url.hostname or "localhost", request.url.port
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        host = lan_ip()
    return f"{request.url.scheme}://{host}" + (f":{port}" if port else "")


@app.get("/api/join")
def join(request: Request):
    # The QR code adds ?start=1: a phone that scans it also starts the TV player.
    url = join_url(request)
    return {"url": url, "qr_url": url + "/?start=1"}


class JoinBody(BaseModel):
    name: str


@app.post("/api/join")
def join_as(body: JoinBody):
    """A phone signed in with its singer's name (also sent again when a phone
    with a saved name opens the page, e.g. after the server restarted)."""
    name = body.name.strip()[:20]
    if not name:
        raise HTTPException(400, "a name is needed")
    if name not in members:
        members.append(name)
    return {"members": members}


@app.get("/qr.svg")
def qr_code(request: Request, start: int = 1):
    """QR code of the join address, drawn here so it works without internet.
    start=1 (the TV's code) also starts the TV player; start=0 (a phone's
    "Invite" code) only joins."""
    try:
        import segno
    except ImportError:
        raise HTTPException(404, "QR codes need the 'segno' package: pip install segno")
    buf = io.BytesIO()
    segno.make(join_url(request) + ("/?start=1" if start else "/"), error="m").save(
        buf, kind="svg", scale=10, border=2, dark="#000000", light="#ffffff", xmldecl=False)
    return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


@app.get("/")
def index():
    # no-cache: browsers must check for a newer page on every load, so an
    # updated page is never served from a stale cache.
    return FileResponse(config.STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/keychange/{name}")
def keychange_file(name: str):
    """The key change's scripts. The type is set here because Windows can have
    .js registered as plain text, and browsers refuse such a script."""
    if name not in ("stretch.js", "shifter.js", "worklet.js"):
        raise HTTPException(404)
    return FileResponse(config.STATIC_DIR / "keychange" / name, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.post("/api/queue")
def add_to_playlist(body: AddSong):
    vid = extract_video_id(body.url)
    if not vid:
        raise HTTPException(400, "not a YouTube link")
    query = (body.lyrics_query or "").strip()
    old = manager.jobs.get(vid)
    if body.as_is and old and old.status != "error":
        # Already in the library (or still being processed): queue it as it is.
        playlist.append({"video_id": vid, "singer": (body.singer or "").strip()[:20]})
        reprioritize()
        return {"added": vid, "position": len(playlist) - 1, "job": old.public()}
    if body.redo_lyrics and not body.skip_lyrics and old and old.status == "done":
        # Processed before: run the AI lyrics again with the new language,
        # lyrics name and duet setting (download and vocal removal are kept).
        redo = "started"
        try:
            manager.redo_lyrics(vid, body.language, duet=body.duet, lyrics_query=query)
            if query:
                _save_query(config.DATA_DIR / vid, query)
        except ValueError as e:
            redo = str(e)
        playlist.append({"video_id": vid, "singer": (body.singer or "").strip()[:20]})
        reprioritize()
        return {"added": vid, "position": len(playlist) - 1, "job": old.public(), "redo": redo}
    job = manager.submit(vid, f"https://www.youtube.com/watch?v={vid}", body.language,
                         priority=len(playlist), skip_lyrics=body.skip_lyrics, duet=body.duet,
                         lyrics_query=query)
    if query and job.status == "done":
        # Processed before: look the lyrics up now with the new name, in the
        # background (only replaces the AI's own lyrics).
        d = config.DATA_DIR / vid
        if _read_json(d / "lyrics.json").get("source", "ai") == "ai" and lyrics_sync.whisper_lyrics(d):
            _save_query(d, query)
            threading.Thread(target=lyrics_sync.auto_online, args=(d, job.title, job.duration, query),
                             daemon=True).start()
    playlist.append({"video_id": vid, "singer": (body.singer or "").strip()[:20]})
    reprioritize()
    return {"added": vid, "position": len(playlist) - 1, "job": job.public()}


@app.post("/api/next")
def next_song():
    if playlist:
        manager.mark_played(playlist.pop(0)["video_id"])
    if player["paused"]:
        player["paused"] = False      # the next song starts playing
        player["rev"] += 1
    reprioritize()
    return {"ok": True}


@app.post("/api/player")
def update_player(body: PlayerUpdate):
    """Change the TV's audio mode, lyrics visibility or fullscreen or pause, from the TV or a phone."""
    if body.mode is not None:
        if body.mode not in ("inst", "orig"):
            raise HTTPException(400, "mode must be 'inst' or 'orig'")
        player["mode"] = body.mode
    if body.show_lyrics is not None:
        player["show_lyrics"] = body.show_lyrics
    if body.fullscreen is not None:
        player["fullscreen"] = body.fullscreen
    if body.paused is not None:
        player["paused"] = body.paused
    if body.lyrics_scale is not None:
        player["lyrics_scale"] = round(min(3.0, max(0.5, body.lyrics_scale)), 2)
    if body.volume is not None or body.muted is not None:
        if body.volume is not None:
            player["volume"] = int(min(100, max(0, body.volume)))
        if body.muted is not None:
            player["muted"] = body.muted
        _save_player_prefs()
    if body.scoring is not None or body.score_level is not None:
        if body.scoring is not None:
            player["scoring"] = body.scoring
        if body.score_level is not None:
            if body.score_level not in ("easy", "normal", "hard"):
                raise HTTPException(400, "score_level must be easy, normal or hard")
            player["score_level"] = body.score_level
        _save_player_prefs()
    if body.score_note is not None:
        player["score_note"] = body.score_note[:200]
    if body.started is not None:
        player["started"] = body.started
    if body.sound_blocked is not None:
        player["sound_blocked"] = body.sound_blocked
    if body.key_ok is not None:
        if body.key_ok != player["key_ok"]:
            log.info("key change %s on this TV: %s", "works" if body.key_ok else "is turned OFF", (body.key_note or "")[:200])
        player["key_ok"] = body.key_ok
    if body.key is not None:
        player["key"] = min(MAX_KEY, max(-MAX_KEY, body.key))
    if not player["key_ok"]:
        player["key"] = 0
    if body.restart:
        player["restart"] += 1
        player["paused"] = False
    player["rev"] += 1
    return player


@app.post("/api/playlist/{index}/remove")
def remove(index: int, video_id: str | None = None):
    """Take a song off the playlist (its files stay; it remains in History).
    video_id guards against the list having changed since the page drew it."""
    if not 0 <= index < len(playlist):
        raise HTTPException(404)
    if video_id and playlist[index]["video_id"] != video_id:
        raise HTTPException(409, "the playlist changed, try again")
    playlist.pop(index)
    reprioritize()
    return {"ok": True}


@app.post("/api/playlist/{index}/up")
def move_up(index: int):
    if not 1 <= index < len(playlist):
        raise HTTPException(404)
    playlist[index - 1], playlist[index] = playlist[index], playlist[index - 1]
    reprioritize()
    return {"ok": True}


@app.post("/api/playlist/{index}/top")
def move_top(index: int, video_id: str | None = None):
    """Play a song next: move it to just below the song playing now (#0)."""
    if not 1 <= index < len(playlist):
        raise HTTPException(404)
    if video_id and playlist[index]["video_id"] != video_id:
        raise HTTPException(409, "the playlist changed, try again")
    playlist.insert(1, playlist.pop(index))
    reprioritize()
    return {"ok": True}


@app.get("/api/state")
def state():
    items = []
    for item in playlist:
        job = manager.jobs.get(item["video_id"])
        lj = config.DATA_DIR / item["video_id"] / "lyrics.json"
        items.append({**item, **(job.public() if job else {}),
                      # changes when the lyrics are replaced, so the TV reloads them
                      "lyrics_rev": lj.stat().st_mtime if lj.exists() else 0})
    return {
        "playlist": items,
        "workers": {"download": config.DOWNLOAD_WORKERS, "model": config.MODEL_WORKERS},
        "queues": manager.queue_depths(),
        "player": player,
        "members": members,
        "mock": config.MOCK,
        "voice_labels": config.VOICE_LABELS,
    }


# ---- direct processing API (no playlist), handy for scripts and load tests ----
@app.post("/api/process")
def process(body: Process):
    vid = extract_video_id(body.url)
    if not vid:
        raise HTTPException(400, "not a YouTube link")
    return manager.submit(vid, f"https://www.youtube.com/watch?v={vid}", body.language, body.priority,
                          skip_lyrics=body.skip_lyrics, duet=body.duet).public()


@app.delete("/api/songs/{video_id}")
async def delete_song(video_id: str):
    """Delete a downloaded song for good (video, backing track, lyrics)."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise HTTPException(404)
    job = manager.jobs.get(video_id)
    if job and job.status.startswith("running:"):
        raise HTTPException(409, "This song is being processed right now. Delete it when it has finished.")
    if not job and not (config.DATA_DIR / video_id).exists():
        raise HTTPException(404, "song not found")
    # Take it off the playlist first, so the TV stops playing it and releases its files.
    before = len(playlist)
    playlist[:] = [p for p in playlist if p["video_id"] != video_id]
    if len(playlist) != before:
        reprioritize()
    try:
        await asyncio.get_running_loop().run_in_executor(None, manager.delete, video_id)
    except RuntimeError:
        raise HTTPException(409, "This song is being processed right now. Delete it when it has finished.")
    except OSError:
        raise HTTPException(409, "Its files are still in use. Try again in a moment.")
    return {"deleted": video_id}


@app.get("/api/search")
async def search(q: str, limit: int = 30):
    """Search YouTube by song name. Each result says whether that song is
    already processed (ready to sing) or already in the playlist. Ready songs
    come first; otherwise YouTube's order is kept."""
    q = q.strip()
    if not q:
        return []
    try:
        results = await asyncio.get_running_loop().run_in_executor(
            None, search_youtube, q, max(1, min(limit, 50)))
    except Exception as e:  # noqa: BLE001
        log.warning("search failed for %r: %s", q, e)
        raise HTTPException(502, "YouTube search failed. Check the internet connection, or update yt-dlp.")
    in_playlist = {item["video_id"] for item in playlist}
    out = []
    for r in results:
        job = manager.jobs.get(r["video_id"])
        ready = (job.status == "done") if job else (config.DATA_DIR / r["video_id"] / "instrumental.mp3").exists()
        out.append({**r, "ready": ready, "in_playlist": r["video_id"] in in_playlist})
    out.sort(key=lambda r: not r["ready"])   # stable: keeps YouTube's order within each group
    return out


# ---- lyrics: real lyric text (LRCLIB or pasted), timed with Whisper ----
def _song_dir(video_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise HTTPException(404)
    d = config.DATA_DIR / video_id
    if not (d / "video.mp4").exists():
        raise HTTPException(404, "song not found")
    return d


def _song_title(video_id: str, d) -> tuple[str, float]:
    job = manager.jobs.get(video_id)
    info, meta = _read_json(d / "info.json"), _read_json(d / "meta.json")
    title = (job and job.title) or meta.get("title") or info.get("title") or ""
    duration = (job and job.duration) or meta.get("duration") or info.get("duration") or None
    return title, duration


def _save_query(d, query: str):
    """Remember the name a song's lyrics were looked up by (meta.json)."""
    meta = _read_json(d / "meta.json")
    if meta and query and meta.get("lyrics_query") != query:
        import json
        meta["lyrics_query"] = query[:100]
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    job = manager.jobs.get(d.name)
    if job and query:
        job.lyrics_query = query[:100]


@app.get("/api/lyrics/{video_id}")
def get_lyrics(video_id: str):
    """Current lyrics as text (one line per row) and where they came from."""
    d = _song_dir(video_id)
    title, _ = _song_title(video_id, d)
    lyr = _read_json(d / "lyrics.json")
    return {
        "video_id": video_id, "title": title,
        "source": lyr.get("source", "ai") if lyr.get("lines") else ("skipped" if lyr.get("skipped") else "none"),
        "source_info": lyr.get("source_info") or {},
        "text": "\n".join(ln.get("text", "") for ln in lyr.get("lines", [])),
        "has_ai": lyrics_sync.whisper_lyrics(d) is not None,
        # for the singer-tag editor: each line's text and M / F / B tag
        "lines": [{"text": ln.get("text", ""), "voice": ln.get("voice")} for ln in lyr.get("lines", [])],
        "voice_source": lyr.get("voice_source") if any(ln.get("voice") for ln in lyr.get("lines", [])) else None,
        # "Redo AI lyrics" needs the saved vocals
        # "Redo AI lyrics" uses the saved vocals, or separates them again from the video
        "can_redo": (d / "video.mp4").exists(),
        "redo_slow": not ((d / "vocals.wav").exists() or ((d / "vocals16k.flac").exists()
                                                       and ((d / "vocals16k.flac").stat().st_size > 0 or config.MOCK))),
        "ai_language": (_read_json(d / "whisper.json") or lyr).get("asked")
                       or (manager.jobs.get(video_id) and manager.jobs[video_id].language) or "auto",
        "query": _read_json(d / "meta.json").get("lyrics_query")
                 or (manager.jobs.get(video_id) and manager.jobs[video_id].lyrics_query)
                 or (lyrics_sync.guess_queries(title) or [title])[0],
    }


@app.get("/api/lyrics/{video_id}/search")
async def search_lyrics(video_id: str, q: str = ""):
    """Look up lyrics on LRCLIB. Best matches for this song first."""
    d = _song_dir(video_id)
    title, duration = _song_title(video_id, d)
    q = q.strip()
    loop = asyncio.get_running_loop()
    found, seen = [], set()
    try:
        # A typed name: plain search plus song/singer searches. Otherwise guesses from the title.
        batches = [lambda: lyrics_sync.search_user(q)] if q else \
            [(lambda g=g: lyrics_sync.search(g)) for g in lyrics_sync.guess_queries(title)[:3]]
        for fetch in batches:
            for c in await loop.run_in_executor(None, fetch):
                if c["id"] not in seen and not c["instrumental"] and (c["synced"] or c["plain"]):
                    seen.add(c["id"])
                    found.append(c)
    except Exception as e:  # noqa: BLE001
        log.warning("lyrics search failed: %s", e)
        raise HTTPException(502, "Could not reach the lyrics site (lrclib.net). Check the internet connection.")
    title_n = lyrics_sync.norm(f"{title} {q}")
    for c in found:
        c["score"] = lyrics_sync._score(c, title_n, duration) or 0
    found.sort(key=lambda c: -c["score"])
    return [{"id": c["id"], "track": c["track"], "artist": c["artist"], "album": c["album"],
             "duration": c["duration"], "synced": bool(c["synced"]), "likely": c["score"] >= 4,
             "text": lyrics_sync.candidate_text(c)} for c in found[:15]]


class VoicesUpdate(BaseModel):
    voices: list[str | None]       # one per lyric line: "M", "F", "B" (both) or None


@app.post("/api/lyrics/{video_id}/voices")
def set_voices(video_id: str, body: VoicesUpdate):
    """Singer tags fixed by hand. They are kept as marks, so re-tagging the
    duet later doesn't undo them."""
    d = _song_dir(video_id)
    lyr = _read_json(d / "lyrics.json")
    lines = lyr.get("lines") or []
    if len(body.voices) != len(lines):
        raise HTTPException(409, "The lyrics changed meanwhile. Open the Lyrics window again.")
    for ln, v in zip(lines, body.voices):
        v = v if v in ("M", "F", "B") else None
        ln["voice"] = v
        if v:
            ln["mark"] = v
        else:
            ln.pop("mark", None)
    lyr["duet"] = any(ln.get("voice") for ln in lines)
    lyr["voice_source"] = "manual"
    import json
    (d / "lyrics.json").write_text(json.dumps(lyr, ensure_ascii=False), encoding="utf-8")
    job = manager.jobs.get(video_id)
    if job:
        job.has_voices = lyr["duet"]
    return {"ok": True, "tagged": sum(1 for ln in lines if ln.get("voice"))}


class LyricsRedo(BaseModel):
    language: str | None = None    # "yue" = Cantonese (Cantonese model), None = auto, or zh / en ...


@app.post("/api/lyrics/{video_id}/redo")
def redo_lyrics(video_id: str, body: LyricsRedo):
    """Run the AI lyrics again in another language, on the saved vocals.
    Lyrics found online or pasted keep their text and get the new timing."""
    _song_dir(video_id)
    lang = (body.language or "").strip() or None
    if lang and not re.fullmatch(r"[a-z]{2,3}", lang):
        raise HTTPException(400, "bad language")
    try:
        job = manager.redo_lyrics(video_id, lang)
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {"ok": True, "job": job.public()}


class LyricsUpdate(BaseModel):
    text: str | None = None        # pasted lyrics (plain, or LRC with [mm:ss.xx] times)
    lrclib_id: int | None = None   # use this LRCLIB entry
    use_ai: bool = False           # switch back to the AI's own lyrics
    query: str | None = None       # the name searched for (remembered for next time)


@app.post("/api/lyrics/{video_id}")
async def set_lyrics(video_id: str, body: LyricsUpdate):
    """Replace a song's lyrics. The text is timed against what the AI heard."""
    d = _song_dir(video_id)
    job = manager.jobs.get(video_id)
    if job and job.status.startswith("running:"):
        raise HTTPException(409, "This song is being processed right now. Try again when it has finished.")
    title, duration = _song_title(video_id, d)
    was_duet = bool(_read_json(d / "lyrics.json").get("duet") or _read_json(d / "meta.json").get("duet")
                    or (job and job.duet))
    loop = asyncio.get_running_loop()

    def work():
        if body.use_ai:
            if not lyrics_sync.use_ai(d):
                raise ValueError("This song has no AI lyrics (it was added with Skip lyrics).")
            return {}
        if body.lrclib_id is not None:
            c = lyrics_sync.get_by_id(body.lrclib_id)
            return lyrics_sync.apply_text(d, lyrics_sync.candidate_text(c), duration,
                                          {"kind": "lrclib", "id": c["id"], "track": c["track"],
                                           "artist": c["artist"], "synced": bool(c["synced"])})
        text = (body.text or "").strip()[:20000]
        if not text:
            raise ValueError("Paste some lyrics first.")
        return lyrics_sync.apply_text(d, text, duration, {"kind": "pasted"})

    try:
        stats = await loop.run_in_executor(None, work)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        log.warning("lyrics update failed for %s: %s", video_id, e)
        raise HTTPException(502, f"Could not update the lyrics: {e}")
    if body.query and body.lrclib_id is not None:
        _save_query(d, body.query.strip())
    lyr = _read_json(d / "lyrics.json")
    if job:
        job.has_lyrics = bool(lyr.get("lines"))
        job.has_voices = False
    # A duet song gets its M/F tags again for the new lines.
    if lyr.get("lines") and was_duet and (d / "vocals16k.flac").exists():
        manager.submit(video_id, f"https://www.youtube.com/watch?v={video_id}", None, priority=0, duet=True)
    return {"ok": True, "source": lyr.get("source", "ai"), "lines": len(lyr.get("lines", [])), **(stats or {})}


# ---- singers and songs (MusicBrainz, stored locally; see decision.md) ----
@app.get("/api/singers")
def singers(q: str = "", region: str = "", offset: int = 0, limit: int = 60, list: int | None = None,
            sort: str = "popular", letter: str = "", kind: str = "", hide_empty: bool = False):
    """The stored singers, or the singers of one of the user's lists (list=id).
    sort=name: A-Z, with how many singers each letter has; letter=C: just C.
    kind: male, female or band. hide_empty: leave out singers with no listeners or no songs."""
    return {**catalog.list_singers(q, region, offset, limit, list_id=list, sort=sort, letter=letter, kind=kind, hide_empty=hide_empty), "status": catalog.status,
            "regions": catalog.REGIONS}


# ---- singer lists made by the user ----
class ListCreate(BaseModel):
    name: str


class ListAdd(BaseModel):
    mbid: str | None = None    # a singer from MusicBrainz (or already stored)
    name: str | None = None    # or: a name MusicBrainz doesn't know (the user confirmed)


@app.get("/api/lists")
def get_lists():
    return catalog.get_lists()


@app.post("/api/lists")
def create_list(body: ListCreate):
    try:
        return catalog.create_list(body.name)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/lists/{list_id}")
def delete_list(list_id: int):
    catalog.delete_list(list_id)
    return {"ok": True}


@app.post("/api/lists/{list_id}/singers")
async def add_to_list(list_id: int, body: ListAdd):
    """Add a singer to a list. With mbid: a singer from MusicBrainz (stored
    locally first if needed). With name only: added by hand, without MusicBrainz."""
    loop = asyncio.get_running_loop()
    try:
        if body.mbid:
            if not re.fullmatch(r"[0-9a-z-]{36}", body.mbid):
                raise HTTPException(404)
            s = await loop.run_in_executor(None, catalog.add_to_list, list_id, body.mbid)
        else:
            s = await loop.run_in_executor(None, catalog.add_local_to_list, list_id, body.name or "")
    except KeyError:
        raise HTTPException(404, "list not found")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("adding to list failed: %s", e)
        raise HTTPException(502, "Could not reach MusicBrainz. Check the internet connection.")
    return {k: s[k] for k in ("mbid", "name", "zh", "en", "region", "type", "disambiguation")}


@app.delete("/api/lists/{list_id}/singers/{mbid}")
def remove_from_list(list_id: int, mbid: str):
    catalog.remove_from_list(list_id, mbid)
    return {"ok": True}


@app.get("/api/singers/status")
def singers_status():
    return catalog.status


@app.post("/api/singers/update")
def singers_update():
    """Download the singer list again (several minutes, in the background),
    then refresh the songs of singers already opened."""
    return {"started": catalog.start_update(), "status": catalog.status}


@app.get("/api/singers/online")
async def singers_online(q: str):
    """Search MusicBrainz by name, for singers missing from the stored list."""
    try:
        return await asyncio.get_running_loop().run_in_executor(None, catalog.search_online, q)
    except Exception as e:  # noqa: BLE001
        log.warning("online singer search failed: %s", e)
        raise HTTPException(502, "Could not reach MusicBrainz. Check the internet connection.")


class SingerAdd(BaseModel):
    mbid: str


@app.post("/api/singers/add")
async def singers_add(body: SingerAdd):
    """Add a singer found online to the stored list (kept through updates)."""
    if not re.fullmatch(r"[0-9a-z-]{36}", body.mbid):
        raise HTTPException(404)
    try:
        s = await asyncio.get_running_loop().run_in_executor(None, catalog.add_singer, body.mbid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:  # noqa: BLE001
        log.warning("adding singer %s failed: %s", body.mbid, e)
        raise HTTPException(502, "Could not reach MusicBrainz. Check the internet connection.")
    return {k: s[k] for k in ("mbid", "name", "zh", "en", "region", "type", "disambiguation")}


def _library_matches(songs: list[dict], singer: dict) -> None:
    """Mark each song with the matching songs already in the local library
    (song["local"]): the song title appears in the video title (or in the
    lyrics name it was added with). Ready songs come first, then videos
    that also name the singer; very short titles (1-2 characters, e.g. 愛) need the singer too."""
    lib = []
    for h in manager.history():
        lib.append((h, catalog.search_key(f'{h["title"]} {h.get("lyrics_query") or ""}')))
    names = [catalog.search_key(n) for n in (singer.get("zh"), singer.get("en"), singer.get("name")) if n]
    names = [n for n in names if len(n) >= 2]
    for song in songs:
        tk = catalog.title_key(song["title"])
        found = []
        if len(tk) >= 1:
            for h, key in lib:
                if tk not in key:
                    continue
                with_singer = any(n in key for n in names)
                if len(tk) <= 2 and not with_singer:
                    continue
                ready = h["has_audio"] and h["status"] == "done"
                found.append((0 if with_singer else 1, 0 if ready else 1,
                              {"video_id": h["video_id"], "title": h["title"], "duration": h["duration"],
                               "ready": ready, "has_lyrics": h["has_lyrics"], "with_singer": with_singer}))
        found.sort(key=lambda x: (x[1], x[0]))   # ready first, then with the singer
        song["local"] = [f[2] for f in found[:3]]


@app.get("/api/singers/{mbid}/songs")
async def singer_songs(mbid: str, refresh: bool = False):
    if not re.fullmatch(r"[0-9a-z-]{36}", mbid):
        raise HTTPException(404)
    try:
        res = await asyncio.get_running_loop().run_in_executor(None, catalog.songs, mbid, refresh)
        _library_matches(res["songs"], res["singer"])
        return res
    except KeyError:
        raise HTTPException(404, "singer not found")
    except Exception as e:  # noqa: BLE001
        log.warning("songs for %s failed: %s", mbid, e)
        raise HTTPException(502, "Could not get the songs from MusicBrainz. Check the internet connection.")


@app.get("/api/top-songs")
async def top_songs(q: str = "", alt: str = "", id: int | None = None, chinese: bool = False):
    """A singer's top songs from Deezer (q: name, alt: another name to try, id: a Deezer artist,
    chinese: the singer is from the Chinese singer list)."""
    if not (q.strip() or id):
        raise HTTPException(400, "Type a singer's name")
    try:
        res = await asyncio.get_running_loop().run_in_executor(None, topsongs.top_songs, [q, alt], id, chinese)
    except Exception as e:  # noqa: BLE001
        log.warning("top songs for %s failed: %s", q or id, e)
        raise HTTPException(502, "Could not reach Deezer for the top songs. Check the internet connection.")
    songs = [dict(x) for x in res["songs"]]          # the cached answer stays unmarked
    _library_matches(songs, {"name": (res["artist"] or {}).get("name") or q, "zh": q, "en": alt})
    return {**res, "songs": songs}


# ---- singing score ----
# The TV page listens to the singer through this PC's microphone and scores
# them against the original singer's melody (melody.json, made once per song
# from the kept vocals). Scores are saved in data/scores.json.
_melody_pool = ThreadPoolExecutor(1, thread_name_prefix="melody")
_melody_busy: set[str] = set()
_melody_failed: dict[str, str] = {}
_SCORES_FILE = config.DATA_DIR / "scores.json"
_scores_lock = threading.Lock()


def _build_melody_bg(video_id: str):
    """Make melody.json in the background (one song at a time)."""
    if video_id in _melody_busy:
        return
    _melody_busy.add(video_id)

    def work():
        try:
            melody.build(config.DATA_DIR / video_id)
            _melody_failed.pop(video_id, None)
        except Exception as e:  # noqa: BLE001
            log.warning("melody for %s failed: %s", video_id, e)
            _melody_failed[video_id] = str(e)
        finally:
            _melody_busy.discard(video_id)
    _melody_pool.submit(work)


def _melody_state(video_id: str) -> str:
    """ready | preparing | needs_prepare (older song: vocals must be separated
    again) | failed | unavailable"""
    d = config.DATA_DIR / video_id
    if melody.exists(d):
        return "ready"
    job = manager.jobs.get(video_id)
    if video_id in _melody_busy or (job and job.melody_only and job.status != "done"):
        return "preparing"
    if video_id in _melody_failed or (job and job.melody_error):
        return "failed"
    if melody.has_vocals(d) or (config.MOCK and (d / "vocals16k.flac").exists()):
        return "can_build"
    if job and job.status != "done":
        return "preparing"                 # still being processed: the melody comes with it
    if (d / "video.mp4").exists() and (d / "instrumental.mp3").exists():
        return "needs_prepare"
    return "unavailable"


@app.get("/api/melody/{video_id}")
def get_melody(video_id: str):
    """The song's reference melody. Songs with kept vocals get it made on the
    first ask (status "preparing" for 10-30 s: ask again)."""
    d = _song_dir(video_id)
    st = _melody_state(video_id)
    if st == "can_build":
        _build_melody_bg(video_id)
        st = "preparing"
    if st == "ready":
        data = _read_json(melody.path(d))
        return {"status": "ready", "hop": data.get("hop", melody.HOP_SEC), "midi10": data.get("midi10", [])}
    return {"status": st, "error": _melody_failed.get(video_id, "")}


@app.post("/api/melody/{video_id}/prepare")
def prepare_melody(video_id: str):
    """Get one older song ready for scoring (vocal removal again, in the background)."""
    _song_dir(video_id)
    _melody_failed.pop(video_id, None)
    if (job := manager.jobs.get(video_id)):
        job.melody_error = ""
    st = _melody_state(video_id)
    if st == "can_build":
        _build_melody_bg(video_id)
    elif st == "needs_prepare":
        if not manager.prepare_melody(video_id):
            raise HTTPException(409, "This song is busy. Try again when it has finished.")
    elif st == "unavailable":
        raise HTTPException(409, "This song's files are missing. Delete it in History and add it again.")
    return {"status": _melody_state(video_id).replace("can_build", "preparing")}


@app.get("/api/score/status")
def score_status():
    """How many library songs are ready for scoring."""
    counts = {"ready": 0, "quick": 0, "slow": 0, "preparing": 0, "failed": 0, "unavailable": 0}
    for h in manager.history():
        st = _melody_state(h["video_id"])
        key = {"ready": "ready", "can_build": "quick", "needs_prepare": "slow",
               "preparing": "preparing", "failed": "failed"}.get(st, "unavailable")
        counts[key] += 1
    counts["total"] = sum(counts.values())
    return counts


@app.post("/api/score/prepare-all")
def score_prepare_all():
    """Get every library song ready for scoring: quick melody step for songs
    with kept vocals, vocal removal again (after all other work) for older ones."""
    quick = slow = skipped = 0
    for h in manager.history():
        vid = h["video_id"]
        _melody_failed.pop(vid, None)                # "Prepare all" tries failed songs again
        job = manager.jobs.get(vid)
        if job:
            job.melody_error = ""
        st = _melody_state(vid)
        if st == "can_build":
            _build_melody_bg(vid)
            quick += 1
        elif st == "needs_prepare":
            if manager.prepare_melody(vid):
                slow += 1
            else:
                skipped += 1
    return {"quick": quick, "slow": slow, "skipped": skipped}


class ScoreIn(BaseModel):
    video_id: str
    score: int
    grade: str = ""
    pitch: int = 0
    coverage: int = 0
    level: str = "normal"
    singer: str = ""
    lines: int = 0


def _read_scores() -> list[dict]:
    try:
        return json.loads(_SCORES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


@app.post("/api/scores")
def add_score(body: ScoreIn):
    """Save a finished song's score; returns the song's best scores."""
    d = _song_dir(body.video_id)
    title, _ = _song_title(body.video_id, d)
    row = {**body.model_dump(), "score": max(0, min(100, body.score)), "title": title,
           "singer": body.singer.strip()[:20], "time": time.time()}
    with _scores_lock:
        rows = _read_scores()
        rows.append(row)
        rows = rows[-2000:]
        try:
            _SCORES_FILE.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            log.warning("could not save the score: %s", e)
    player["last_score"] = {k: row[k] for k in ("title", "score", "grade", "singer")}
    player["rev"] += 1
    return {"saved": row, "best": _best_scores(body.video_id, rows)}


def _best_scores(video_id: str, rows: list[dict], n: int = 5) -> list[dict]:
    mine = [r for r in rows if r.get("video_id") == video_id]
    mine.sort(key=lambda r: (-r.get("score", 0), r.get("time", 0)))
    return mine[:n]


@app.get("/api/scores")
def get_scores(video_id: str | None = None, limit: int = 20):
    rows = _read_scores()
    if video_id:
        return _best_scores(video_id, rows, limit)
    return sorted(rows, key=lambda r: -r.get("time", 0))[:limit]


@app.get("/api/hits")
def hits():
    """Hong Kong / Taiwan hit songs by year (app/hits.json, built by tools/build_hits.py)."""
    return FileResponse(config.ROOT / "app" / "hits.json", media_type="application/json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/api/history")
def history():
    """All songs downloaded before (finished or not), most recently played first."""
    in_playlist = {item["video_id"] for item in playlist}
    return [{**h, "in_playlist": h["video_id"] in in_playlist} for h in manager.history()]


@app.get("/api/jobs")
def jobs():
    return sorted((j.public() for j in manager.jobs.values()), key=lambda j: j["priority"])


@app.get("/api/jobs/{video_id}")
def job(video_id: str):
    j = manager.jobs.get(video_id)
    if not j:
        raise HTTPException(404)
    return j.public()
