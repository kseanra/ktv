"""A singer's top songs, from the free Deezer API (no key, no sign-up).

Deezer ranks each artist's songs by how much they are played there, and
covers Cantonese / Mandarin pop as well as Western singers. Last.fm's
artist.getTopTracks is used instead when Deezer finds nothing and a free
Last.fm API key is set (KARAOKE_LASTFM_KEY). Answers are kept in memory for
12 hours, so opening the same singer again needs no internet.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request

from . import config

log = logging.getLogger("karaoke.topsongs")

DEEZER = "https://api.deezer.com"
LASTFM = "https://ws.audioscrobbler.com/2.0/"
USER_AGENT = "Karaoken/1.0 ( https://github.com/kseanra/ktv )"
LIMIT = 50
CACHE_SECONDS = 12 * 3600

# Brackets after a song name: "(Live)", "(feat. ...)", "(from the series ...)".
_EXTRA = re.compile(r"\s*[(（\[][^)）\]]*[)）\]]")

_cache: dict[tuple, tuple[float, dict]] = {}
_lock = threading.Lock()


def _get(url: str, params: dict) -> dict:
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8"))
    if isinstance(d, dict) and d.get("error") and not d.get("data"):
        raise RuntimeError(f"{url}: {d['error']}")
    return d


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").casefold() if ch.isalnum())


def _artist(a: dict) -> dict:
    return {"id": a["id"], "name": a.get("name", ""), "fans": a.get("nb_fan") or 0,
            "picture": a.get("picture_medium") or a.get("picture") or ""}


def _simplified(s: str) -> str:
    try:
        import opencc
        return opencc.OpenCC("t2s").convert(s)
    except Exception:  # noqa: BLE001
        return s


def _find_artists(names: list[str]) -> list[dict]:
    """Deezer artists for the first name that finds any; best match first.
    An exact name match wins over Deezer's own relevance order. Deezer often
    knows a Chinese singer only by the Simplified name (邓紫棋, not 鄧紫棋), so
    that is tried last."""
    names = names + [x for x in (_simplified(n) for n in names) if x not in names]
    for q in names:
        if not q:
            continue
        found = [_artist(a) for a in _get(f"{DEEZER}/search/artist", {"q": q, "limit": 10}).get("data") or []]
        if not found:
            continue
        keys = {_norm(n) for n in names if n}
        exact = [a for a in found if _norm(a["name"]) in keys]
        if exact:
            best = max(exact, key=lambda a: a["fans"])
            found = [best] + [a for a in found if a is not best]
        return found
    return []


def _deezer_top(artist_id: int) -> list[dict]:
    rows = _get(f"{DEEZER}/artist/{artist_id}/top", {"limit": LIMIT}).get("data") or []
    songs, seen = [], set()
    for t in rows:
        title = (t.get("title_short") or t.get("title") or "").strip()
        title = _EXTRA.sub("", title).strip() or title      # "这样很好 (Isha's Song) (from ...)" -> "这样很好"
        k = _norm(title)
        if not title or k in seen:            # the same song twice (album + single, live ...)
            continue
        seen.add(k)
        songs.append({"title": title, "full_title": t.get("title") or title,
                      "length": t.get("duration") or None, "album": (t.get("album") or {}).get("title") or "",
                      "rank": t.get("rank") or 0})
    return songs


def _lastfm_top(name: str) -> dict | None:
    if not config.LASTFM_KEY or not name:
        return None
    d = _get(LASTFM, {"method": "artist.gettoptracks", "artist": name, "autocorrect": 1,
                      "limit": LIMIT, "api_key": config.LASTFM_KEY, "format": "json"})
    tracks = (d.get("toptracks") or {}).get("track") or []
    if not tracks:
        return None
    artist = (d.get("toptracks") or {}).get("@attr", {}).get("artist") or name
    return {"source": "lastfm", "artist": {"id": None, "name": artist, "fans": 0, "picture": ""}, "others": [],
            "songs": [{"title": t["name"], "full_title": t["name"], "length": None, "album": "",
                       "listens": int(t.get("playcount") or 0)} for t in tracks if t.get("name")]}


def top_songs(names: list[str], artist_id: int | None = None) -> dict:
    """{source, artist: {id, name, fans, picture}, others: [artists], songs: [...]}, top song first.
    names: the singer's names to try in order (e.g. Chinese, then English).
    artist_id: a Deezer artist picked from `others` (when the first match was wrong)."""
    names = [n.strip() for n in names if n and n.strip()]
    key = (artist_id, tuple(names))
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    res = None
    try:
        if artist_id:
            a = _artist(_get(f"{DEEZER}/artist/{artist_id}", {}))
            res = {"source": "deezer", "artist": a, "others": [], "songs": _deezer_top(a["id"])}
        else:
            found = _find_artists(names)
            if found:
                res = {"source": "deezer", "artist": found[0], "others": found[1:6],
                       "songs": _deezer_top(found[0]["id"])}
    except Exception as e:  # noqa: BLE001
        log.warning("Deezer top songs for %s failed: %s", names or artist_id, e)
        if not config.LASTFM_KEY:
            raise
    if (not res or not res["songs"]) and not artist_id:
        for n in names:
            alt = _lastfm_top(n)
            if alt:
                res = alt
                break
    if res is None:
        res = {"source": "deezer", "artist": None, "others": [], "songs": []}
    with _lock:
        _cache[key] = (time.time(), res)
    return res
