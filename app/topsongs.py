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
MIN_SONGS = 30                   # fewer top songs than this: add songs from the song search
MAX_MERGE = 4                    # Deezer entries of one singer to combine
CACHE_SECONDS = 12 * 3600

_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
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


def _find_artists(names: list[str]) -> tuple[list[dict], list[dict]]:
    """(matches, others). Deezer often lists one singer several times, each
    with only some of the songs: 譚詠麟 and Alan Tam, 容祖兒 / 容祖儿 / Joey Yung.
    So every name is searched (also in Simplified Chinese), and every artist
    whose name is exactly one of them is a match, most fans first. With no
    exact match, Deezer's best guess is the match. others: other artists found."""
    names = names + [x for x in (_simplified(n) for n in names) if x not in names]
    keys = {_norm(n) for n in names if _norm(n)}
    found: dict[int, dict] = {}
    first = None
    for q in names:
        if not q:
            continue
        for a in (_artist(x) for x in _get(f"{DEEZER}/search/artist", {"q": q, "limit": 10}).get("data") or []):
            found.setdefault(a["id"], a)
            first = first or a
    if not found:
        return [], []
    matches = sorted((a for a in found.values() if _norm(a["name"]) in keys), key=lambda a: -a["fans"])
    if not matches:
        matches = [first]
    ids = {a["id"] for a in matches}
    return matches, [a for a in found.values() if a["id"] not in ids]


def _song(t: dict) -> dict | None:
    title = (t.get("title_short") or t.get("title") or "").strip()
    title = _EXTRA.sub("", title).strip() or title      # "这样很好 (Isha's Song) (from ...)" -> "这样很好"
    if not title:
        return None
    return {"title": title, "full_title": t.get("title") or title,
            "length": t.get("duration") or None, "album": (t.get("album") or {}).get("title") or "",
            "rank": t.get("rank") or 0}


def _searched_songs(names: list[str], ids: set[int]) -> list[dict]:
    """More songs of these artists from Deezer's song search: an artist's
    "top" list is sometimes only a few songs long."""
    out = []
    for q in names:
        for t in _get(f"{DEEZER}/search", {"q": q, "limit": 100}).get("data") or []:
            if (t.get("artist") or {}).get("id") in ids:
                s = _song(t)
                if s:
                    out.append(s)
    return out


def _cjk_share(songs: list[dict]) -> float:
    return sum(1 for x in songs if _CJK.search(x["title"])) / len(songs) if songs else 0.0


def _pick(matches: list[dict], chinese: bool) -> tuple[list[dict], list[list[dict]]]:
    """The artists (and their top songs) to combine: every match with a
    Chinese name, plus one with a Latin name. Latin names are shared by many
    artists (Mayday and MAYDAY!, several "Beyond"s), so only the best-known
    is taken; for a Chinese singer known only by a Latin name, the one with
    the most Chinese song titles (if many are)."""
    cjk = [a for a in matches if _CJK.search(a["name"])][:MAX_MERGE]
    latin = [a for a in matches if not _CJK.search(a["name"])][:3]
    picked = [(a, _deezer_top(a["id"])) for a in cjk]
    if latin:
        if chinese and not cjk and len(latin) > 1:
            tops = [(a, _deezer_top(a["id"])) for a in latin]
            best = max(tops, key=lambda x: _cjk_share(x[1]))
            picked.append(best if _cjk_share(best[1]) >= 0.3 else tops[0])
        else:
            picked.append((latin[0], _deezer_top(latin[0]["id"])))
    picked.sort(key=lambda x: -x[0]["fans"])
    return [a for a, _ in picked], [songs for _, songs in picked]


def _merge(lists: list[list[dict]]) -> list[dict]:
    """One list from several artists' top songs: the same song once (its best
    rank), most played first."""
    if len(lists) == 1 and len(lists[0]) >= MIN_SONGS:
        return lists[0]
    best: dict[str, dict] = {}
    for songs in lists:
        for s in songs:
            k = _norm(s["title"])
            if k not in best or s["rank"] > best[k]["rank"]:
                best[k] = s
    return sorted(best.values(), key=lambda s: -s["rank"])[:LIMIT]


def _deezer_top(artist_id: int) -> list[dict]:
    rows = _get(f"{DEEZER}/artist/{artist_id}/top", {"limit": LIMIT}).get("data") or []
    songs, seen = [], set()
    for t in rows:
        s = _song(t)
        if not s or _norm(s["title"]) in seen:    # the same song twice (album + single, live ...)
            continue
        seen.add(_norm(s["title"]))
        songs.append(s)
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


def top_songs(names: list[str], artist_id: int | None = None, chinese: bool = False) -> dict:
    """{source, artist: {id, name, fans, picture}, others: [artists], songs: [...]}, top song first.
    names: the singer's names to try in order (e.g. Chinese, then English).
    artist_id: a Deezer artist picked from `others` (when the first match was wrong).
    chinese: a singer from the Chinese singer list (also true when a name is in Chinese)."""
    names = [n.strip() for n in names if n and n.strip()]
    chinese = chinese or any(_CJK.search(n) for n in names)
    key = (artist_id, tuple(names), chinese)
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
            matches, others = _find_artists(names)
            if matches:
                found = matches
                matches, lists = _pick(matches, chinese)
                others = [a for a in found if a not in matches] + others
                if sum(len(x) for x in lists) < MIN_SONGS:
                    lists.append(_searched_songs([a["name"] for a in matches], {a["id"] for a in matches}))
                res = {"source": "deezer", "artist": matches[0], "merged": [a["name"] for a in matches],
                       "others": others[:6], "songs": _merge(lists)}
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
