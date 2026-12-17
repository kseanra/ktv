"""Build app/hits.json: yearly hit songs for Hong Kong and Taiwan.

The lists come from Chinese Wikipedia (text under CC BY-SA 4.0), read once
here and shipped with the app, so the "Hits" list works offline.

    python tools/build_hits.py            # writes app/hits.json

Sources (each a Wikipedia page; the year of each list is the year of the songs):
  Hong Kong  RTHK 十大中文金曲 (1978+), TVB 勁歌金曲獎 (1982+)
  Taiwan     金曲獎 年度歌曲 nominees (1989-1995, 2005+),
             中華音樂人交流協會 年度十大單曲 (1997+)

Needs only the Python standard library.
"""
from __future__ import annotations

import datetime
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://zh.wikipedia.org/w/api.php"
OUT = Path(__file__).resolve().parent.parent / "app" / "hits.json"

# id, region, short label, Wikipedia page, how to read it
SOURCES = [
    ("rthk", "hk", "RTHK 十大中文金曲", "十大中文金曲頒獎音樂會十大中文金曲獎", "table"),
    ("tvb", "hk", "TVB 勁歌金曲", "勁歌金曲頒獎典禮勁歌金曲獎", "table"),
    ("gma", "tw", "金曲獎 年度歌曲入圍", "年度歌曲獎 (金曲獎)", "gma"),
    ("cmea", "tw", "音樂人交流協會 年度十大單曲", "中華音樂人交流協會", "table"),
]

SONG_COL = re.compile(r"得獎作品|歌曲|單曲名稱|曲目")
SINGER_COL = re.compile(r"歌手|主唱|演唱")
YEAR = re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")


def fetch_wikitext(title: str) -> str:
    q = urllib.parse.urlencode({"action": "parse", "prop": "wikitext", "page": title, "redirects": 1,
                                "format": "json", "formatversion": 2})
    req = urllib.request.Request(f"{API}?{q}", headers={"User-Agent": "KaraokeHitsBuilder/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["parse"]["wikitext"]


# ---------------- wikitext helpers ----------------
def strip_templates(s: str) -> str:
    """Remove {{...}} (nested) except HideH, whose Head line carries the year."""
    out, i, n = [], 0, len(s)
    while i < n:
        if s.startswith("{{", i) and not s.startswith("{{HideH", i):
            depth, j = 0, i
            while j < n:
                if s.startswith("{{", j): depth += 1; j += 2
                elif s.startswith("}}", j):
                    depth -= 1; j += 2
                    if depth == 0: break
                else: j += 1
            i = j
        else:
            out.append(s[i]); i += 1
    return "".join(out)


def prepare(text: str) -> str:
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"<ref[^>]*/>", "", text)
    text = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.S)
    return strip_templates(text)


def clean(s: str) -> str:
    s = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", s)        # [[link|text]] -> text
    s = re.sub(r"\[https?://\S+\s*([^\]]*)\]", r"\1", s)           # [url text] -> text
    s = re.sub(r"<[^>]+>", " ", s)                                  # html tags
    s = s.replace("'''", "").replace("''", "")
    s = re.sub(r"-\{(.*?)\}-", r"\1", s)
    s = s.replace("\u3000", "").replace("&nbsp;", " ")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^《(.*)》$", r"\1", s).strip()
    return s.strip(" *＊#")


def split_cell(raw: str) -> tuple[int, str]:
    """'rowspan=2 | text' -> (2, 'text'). A bar inside [[..]] is not a separator."""
    depth, cut = 0, -1
    for i, ch in enumerate(raw):
        if raw.startswith("[[", i): depth += 1
        elif raw.startswith("]]", i): depth -= 1
        elif ch == "|" and depth == 0 and not raw.startswith("||", i):
            cut = i; break
    span = 1
    if cut >= 0 and "=" in raw[:cut] or cut >= 0 and raw[:cut].strip() == "":
        m = re.search(r'rowspan\s*=\s*"?(\d+)', raw[:cut])
        span = int(m.group(1)) if m else 1
        raw = raw[cut + 1:]
    return span, raw


def tables(text: str):
    """Yield (context_year_text, rows) for each table; a row is a list of
    (is_header, rowspan, text) cells."""
    context = ""
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m = re.match(r"^(=+)\s*(.*?)\s*\1$", line)
        if m:
            context = m.group(2)
        m = re.match(r"^\|\s*Head\s*=\s*(.*)$", line)
        if m:
            context = m.group(1)
        if line.startswith("{|"):
            rows, row, depth = [], [], 1
            i += 1
            while i < len(lines) and depth:
                l = lines[i].strip()
                if l.startswith("{|"): depth += 1
                elif l.startswith("|}"):
                    depth -= 1
                    if not depth: break
                if depth > 1: i += 1; continue
                if l.startswith("|-"):
                    if row: rows.append(row)
                    row = []
                elif l.startswith("|+"):
                    pass
                elif l.startswith("!") or l.startswith("|"):
                    hdr = l.startswith("!")
                    parts = re.split(r"!!|\|\|", l[1:]) if hdr else re.split(r"\|\|", l[1:])
                    for p in parts:
                        span, t = split_cell(p)
                        row.append([hdr, span, t])
                elif row:
                    row[-1][2] += "\n" + l                     # a cell that runs over lines
                i += 1
            if row: rows.append(row)
            yield context, rows
        i += 1


def grid(rows):
    """Expand rowspans: returns header texts and body rows as lists of text."""
    carry: dict[int, list] = {}                 # column -> [rows left, text]
    out = []
    for row in rows:
        cells, col, k = [], 0, 0
        while k < len(row) or col in carry:
            if col in carry:
                left, t = carry[col]
                cells.append((False, t))
                carry[col][0] -= 1
                if carry[col][0] <= 0: del carry[col]
            else:
                hdr, span, t = row[k]; k += 1
                cells.append((hdr, t))
                if span > 1: carry[col] = [span - 1, t]
            col += 1
        out.append(cells)
    return out


def last_year(s: str) -> int | None:
    ys = YEAR.findall(clean(s))
    return int(ys[-1]) if ys else None


def read_table_page(text: str):
    """Tables whose header has a song column and a singer column (RTHK, TVB, CMEA)."""
    found = []
    for context, rows in tables(text):
        g = grid(rows)
        song_i = singer_i = None
        year = last_year(context)
        for r_i, cells in enumerate(g):
            heads = [clean(t) for h, t in cells]
            if all(h for h, _ in cells):                # header row(s)
                if len(cells) == 1 and last_year(heads[0]): year = last_year(heads[0])
                for c, h in enumerate(heads):
                    if song_i is None and SONG_COL.search(h): song_i = c
                    elif singer_i is None and SINGER_COL.search(h): singer_i = c
                continue
            if song_i is None or singer_i is None or year is None: break
            if max(song_i, singer_i) >= len(cells): continue
            title, singer = clean(cells[song_i][1]), clean(cells[singer_i][1])
            # skip stray rows such as the ranking numbers of a statistics table
            if title and singer and not YEAR.fullmatch(title) and not re.fullmatch(r"\d{1,2}(\.\d)?", title):
                found.append((year, title, singer))
    return found


def read_gma(text: str):
    """金曲獎 年度歌曲 table: '歌名 ／《專輯》／ 公司 ／ 演唱者：X ／ ...' with the ceremony year in a column."""
    found = []
    for _, rows in tables(text):
        g = grid(rows)
        for cells in g:
            if any(h for h, _ in cells): continue
            texts = [t for _, t in cells]
            ycell = next((t for t in texts if re.match(r"\s*(19|20)\d\d", clean(t))), None)
            if not ycell: continue
            year = last_year(ycell.split("<br")[0])
            m = re.search(r"第\s*(\d+)\s*屆", ycell)
            # The 2nd-6th awards (Dec 1990 - 1994) were held late in the year of
            # their songs; the others early in the next year.
            if not (m and 2 <= int(m.group(1)) <= 6): year -= 1
            for t in texts:
                if "演唱者" not in t: continue
                c = clean(t.replace("<br/>", "\n").replace("<br />", "\n"))
                title = clean(re.split(r"／|\n|《", t.replace("<br/>", "\n"), maxsplit=1)[0])
                m = re.search(r"演唱者[:：]\s*(.*?)\s*(?:／|$)", c)
                if title and m:
                    found.append((year, title, clean(m.group(1))))
    return found


def song_key(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.lower())


def build(fetch=fetch_wikitext) -> dict:
    data = {"generated": datetime.date.today().isoformat(),
            "license": "Song lists from Chinese Wikipedia, CC BY-SA 4.0",
            "sources": [], "hk": {}, "tw": {}}
    for idx, (sid, region, label, page, kind) in enumerate(SOURCES):
        text = prepare(fetch(page))
        rows = read_gma(text) if kind == "gma" else read_table_page(text)
        years = sorted({y for y, _, _ in rows})
        data["sources"].append({"id": sid, "region": region, "name": label, "page": page,
                                "url": "https://zh.wikipedia.org/wiki/" + urllib.parse.quote(page.replace(" ", "_")),
                                "songs": len(rows), "years": [years[0], years[-1]] if years else []})
        bucket = data[region]
        for year, title, singer in rows:
            lst = bucket.setdefault(str(year), [])
            same = next((s for s in lst if song_key(s[0]) == song_key(title)), None)
            if same:
                if idx not in same[2]: same[2].append(idx)
            else:
                lst.append([title, singer, [idx]])
        print(f"{sid}: {len(rows)} rows, {years[:1]}–{years[-1:]}", file=sys.stderr)
    for region in ("hk", "tw"):
        data[region] = dict(sorted(data[region].items()))
    for idx, src in enumerate(data["sources"]):
        src["songs"] = sum(idx in song[2] for lst in data[src["region"]].values() for song in lst)
    return data


def dumps(d: dict) -> str:
    """Compact JSON with one year per line, so a rebuild gives a readable diff."""
    j = lambda v: json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    head = ",".join(f"{j(k)}:{j(v)}" for k, v in d.items() if k not in ("sources", "hk", "tw"))
    parts = ["{" + head + ",", '"sources":[', ",\n".join(j(x) for x in d["sources"]) + "],"]
    for i, region in enumerate(("hk", "tw")):
        rows = ",\n".join(f"{j(y)}:{j(songs)}" for y, songs in d[region].items())
        parts.append(f"{j(region)}:{{\n{rows}}}" + ("," if i == 0 else "}"))
    return "\n".join(parts) + "\n"


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else OUT
    out.write_text(dumps(build()), encoding="utf-8")
    print(f"wrote {out}", file=sys.stderr)
