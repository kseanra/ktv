# Karaoken

A minimal working version of the DimSing-style pipeline:

paste a YouTube link → download the video → AI vocal removal → AI lyrics with
per-word timing → play the video with a backing-track toggle and word-by-word
lyrics. Several songs are processed at once through a priority job queue.

```
app/
  config.py    settings (all overridable with environment variables)
  jobs.py      job queue: dedup cache, priorities, worker pools  <- the concurrency part
  pipeline.py  the stages: yt-dlp download, vocal separation, faster-whisper lyrics
  separators.py vocal separators: MDX-Net on OpenVINO (default) and Demucs
  lyrics_sync.py real lyrics from LRCLIB / pasted, timed with Whisper's words
  catalog.py    Chinese singer / song list from MusicBrainz (data/catalog.sqlite3)
tools/
  bench_separation.py  compare separation speed/quality on a downloaded song
  server.py    FastAPI: shared playlist + processing API + media files
static/
  index.html   player (TV/PC) and phone remote (phones get it automatically)
data/          one folder per YouTube video ID = the cache
```

## Install the app (nothing else needed)

The installers contain everything: Python and its libraries, ffmpeg, Deno and
the AI models (vocal removal, lyrics, Cantonese lyrics, duet voices). Only an
internet connection is needed, to get songs from YouTube.

| Computer | File |
|---|---|
| Mac with Intel (macOS 12 or newer) | `Karaoken-…-Mac-Intel.dmg` |
| Mac with Apple Silicon, M1 or later (macOS 12 or newer) | `Karaoken-…-Mac-AppleSilicon.dmg` |
| Windows 10 (1809 or newer) / 11, 64-bit Intel or AMD | `Karaoken-…-Windows-Setup.exe` |

- **Mac**: open the .dmg and drag Karaoken onto Applications. The first time,
  macOS says it can't check the app, because it isn't signed with a paid Apple
  certificate. On macOS 12-14, right-click Karaoken, choose *Open*, then *Open*
  again. On macOS 15 or newer, try to open it once, then go to System Settings →
  Privacy & Security → *Open Anyway*. If macOS asks about incoming connections,
  choose *Allow*, or phones can't connect.
- **Windows**: run the setup. If "Windows protected your PC" appears (the file
  isn't signed), click *More info* → *Run anyway*. Setup asks for administrator
  rights so that it can let phones on your own network through the firewall.

Karaoken opens the TV page in your browser and shows a small window with the
address for phones. Keep that window open while you sing; *Quit* stops the app.
Songs, scores and the log file (`karaoken.log`) are kept in
`~/Library/Application Support/Karaoken` (Mac) or `%LOCALAPPDATA%\Karaoken`
(Windows). Updating or removing the app doesn't touch them. To bring songs over
from a `setup.sh` / `setup.bat` copy, copy what is in its `data` folder there.

YouTube changes often, and yt-dlp has to follow. If downloads stop working, a
newly built installer brings the latest yt-dlp.

**Making the installers**: on GitHub, *Actions → Installers → Run workflow*
builds all three and tries each on a fresh computer. Fill in a version such as
`1.0.0` to also publish them on the Releases page once every test has passed;
leave it empty to only get them on the run's page. Pushing a tag such as
`v1.0.0` publishes too. On your own computer: `python packaging/build.py --version 1.0.0` builds
the one for that computer (needs [uv](https://docs.astral.sh/uv/), plus the
Xcode command line tools on a Mac or Inno Setup 6 on Windows).

The rest of this page is for running Karaoken from its source code.

## Requirements (Windows)

1. **Python 3.11–3.14** (64-bit) from python.org. Tick "Add python.exe to PATH".
2. **ffmpeg**: nothing to do. A copy is installed with the Python packages (`imageio-ffmpeg`).
   If you have your own ffmpeg on PATH, that one is used instead.
3. **Deno** (recent yt-dlp versions need a JavaScript runtime to read YouTube):
   `winget install DenoLand.Deno`.
4. Disk: about 3 GB for PyTorch plus models. The models download automatically
   on first use (MDX-Net vocal model about 65 MB, Whisper "small" about 500 MB, "large-v3" about 3 GB).

## Setup and run (Windows)

```bat
cd D:\sandbox\karaoke-prototype
setup.bat          :: creates .venv and installs everything (takes a while)
run-mock.bat       :: try the UI first: fake songs, no YouTube or models needed
run.bat            :: the real thing
```

Open **http://localhost:8000**, click *Start player*, then type a song name (or paste a YouTube link).
On a phone on the same Wi-Fi, open `http://<your-PC-IP>:8000` to add
songs (allow Python through Windows Firewall when asked; `ipconfig` shows the IP).

The first real song is slower because the models download. Vocal removal uses
an MDX-Net model on Intel OpenVINO, which is about 2× faster than Demucs on CPU
and also runs on an Intel Arc / integrated GPU when one is found (the start-up
log says which device it picked).

### Measuring vocal-removal speed on your machine

```bat
.venv\Scripts\activate
python tools\bench_separation.py data\<video_id>\video.mp4 --seconds 60
```

It times each option on a 60-second excerpt (the old Demucs setup, faster
Demucs, MDX-Net on CPU, and on your GPU if available), and writes each result
to `bench_out\` so you can listen to them. Add `--threads 6` to try only the
fast cores of a hybrid Intel CPU.

## Setup and run (macOS)

Needs **Python 3.11–3.13** on Apple Silicon (M1–M4), or **3.11–3.12** on an
Intel Mac: the python.org installer or `brew install python@3.12`. ffmpeg is
included. YouTube downloads need a JavaScript runtime: setup offers to install
**Deno** with its official installer (`curl -fsSL https://deno.land/install.sh | sh`,
a ready-made program for macOS 12 or newer, no Xcode needed). Don't use
`brew install deno` on macOS 12: Homebrew no longer supports it and tries to
compile Deno, which demands Xcode 15. Node.js, QuickJS or Bun also work if you
already have one.

```zsh
cd karaoke-prototype
zsh setup.sh       # creates .venv and installs everything (safe to re-run)
./run-mock.sh      # try the UI with fake songs
./run.sh           # the real thing
```

Open http://localhost:8000; phones use `http://<your-Mac-IP>:8000` (setup
prints it). Allow incoming connections for Python if macOS asks.

- Apple Silicon gets the same packages as Windows. Vocal removal and lyrics
  run on the CPU (OpenVINO and Whisper have no Apple GPU support here).
- Intel Macs install without Demucs (a library it needs has no Intel-Mac
  build) and without PyTorch. The default MDX-Net separator doesn't need
  PyTorch, and keeping it out matters: PyTorch and Whisper each bundle Intel's
  OpenMP runtime, and having both in the server crashed it ("OMP: Error #15",
  then a segmentation fault). Re-running `zsh setup.sh` removes a PyTorch an
  older setup installed.
- A `.venv` copied over from Windows is set aside and a Mac one is created.
- Same behaviour as the Windows scripts: `run.sh` keeps Whisper on the CPU
  (`KARAOKE_DEVICE=cpu`, like `run.bat`; set it yourself to override), and
  `setup.sh` also checks ONNX Runtime and downloads the voice fingerprint
  model for duet tags (26 MB) up front. `reset-gpu.bat` has no Mac version:
  the NVIDIA packages it removes are never installed on a Mac.
- HTTPS certificates: Python from python.org has no root certificates of its
  own, which made downloads fail with `CERTIFICATE_VERIFY_FAILED`. The app now
  verifies against the macOS Keychain (the `truststore` package). If you still
  see that error, run *Install Certificates.command* in Applications > Python 3.x.

### NVIDIA GPU (optional, much faster)

After `setup.bat` (check pytorch.org/get-started for the CUDA version that matches your driver):

```bat
.venv\Scripts\activate
pip install torch --index-url https://download.pytorch.org/whl/cu128 --force-reinstall
set KARAOKE_WHISPER_MODEL=large-v3
set KARAOKE_SEPARATOR=demucs
run.bat
```

faster-whisper on GPU also needs the cuBLAS/cuDNN libraries; if it complains, run
`pip install nvidia-cublas-cu12 nvidia-cudnn-cu12==9.*`, or set `KARAOKE_DEVICE=cpu`.

## Using it

- **Singers** (phone tab, or the TV panel's *Singers* tab): Chinese singers
  from MusicBrainz (Hong Kong, Taiwan, mainland China, Macau, and Chinese-named
  singers from Singapore and Malaysia), searchable in Chinese (Traditional or
  Simplified) or English; best matches first. A singer missing from the list
  can be found with *Not here? Search MusicBrainz* and added.
  **Your own lists:** *+ New list* makes a singer list (e.g. 我的最愛); pick it
  in the list menu, then *+ Add singer*: the name is checked on MusicBrainz
  first (pick the right one), and a singer MusicBrainz doesn't know can still
  be added after confirming (no song list; YouTube search by name). ✕ removes a
  singer from the list; *Delete list* (tap twice) removes the list. The first time, tap
  **Update list** to download it (about 10-20 minutes, in the background). Tap a
  singer for their songs (fetched from MusicBrainz the first time, then kept
  offline), sorted Popular (plays on ListenBrainz) / A–Z / Newest; singers are listed
  by listener count from ListenBrainz (MusicBrainz's sister project), top
  singers first; tap a song to search YouTube for
  "song singer". Songs already in your library are marked *in library*, and
  appear first in the results ("In your library", ready to add straight away).
  *Update list* refreshes the singers and the songs already opened. Stored in `data/catalog.sqlite3`. Why it works this way:
  [decision.md](decision.md).

- **Adding a song**: *Add to playlist* (or *+ Add* in History) opens a popup
  with two options, then *Add* adds it:
  - **Skip lyrics**: only remove the vocals (saves the lyrics step). The vocals are kept, so adding the song again with
  the box unticked extracts the lyrics later, without redoing anything else.
  - **Male + female duet**: each lyric line gets
  an **M**, **F** or **B** (both together) tag, filling blue, pink or green.
  1. Lyric marks come first: lyrics (online or pasted) with `男：`, `女：`,
     `合：`, `(男)`, `【女】`, `M:`, `F:` are tagged from those marks directly
     (合 = B).
  2. Other lines: **voice fingerprints**. Each line's vocals go through the
     WeSpeaker speaker-embedding model (26 MB, downloaded once into
     `data/models`, runs on the CPU with ONNX Runtime), which captures the
     voice's timbre rather than its pitch. The lines are split into the song's
     two voices, and each voice is named M or F by its overall pitch. On test
     duets this got 99.6% of lines right versus 69.5% from pitch alone (real
     duets score lower). Falls back to pitch if the song doesn't split into
     two clear voices. Lines sung together are found when the line sounds
     like a mix of both voices and two pitches are heard at once (or a part
     in brackets suggests the other singer joins in) and are tagged B.
     `set KARAOKE_VOICE_METHOD=pitch` uses pitch only.
  3. **Fix by hand**: Lyrics window → *Singer tags*: tap a tag to cycle
     M → F → B → none, *Swap M ↔ F*, *Save tags* (kept through re-tagging).
  Adding a finished song again from History with the box ticked only runs
  the tagging (about 10 s), because a small copy of the vocals
  (`vocals16k.flac`, ~4 MB) is kept. Labels can be changed, e.g.
  `set KARAOKE_VOICE_LABELS=男,女,合`. Why: [decision.md](decision.md).
- **History** tab: every song downloaded so far, newest played first, with a
  search box. *+ Add* puts it back in the playlist; finished songs are ready
  instantly.
- **Removing / deleting**: ✕ on a playlist song takes it off the playlist (it
  stays in History; the song playing now needs a second tap). **Delete** in
  History removes the song's files from `data\` for good, after a second tap
  to confirm, and takes it off the playlist. A song that is being processed
  right now can't be deleted until it finishes.
- **Lyrics size**: **A− / A+** on the TV's player bar or the phone card, 50% to
  300% in 10% steps (default 120%). Shared like the other TV settings.
- **Lyrics: on/off** (player bar) hides the lyrics; it shows *No lyrics* for
  songs without them.
- **Starting the TV player**: browsers only play sound after a click on the
  page, so the TV shows *Start player*. You can also start it from a phone
  (*▶ Start TV player* on the phone card). If the TV browser blocks sound, a
  phone start plays muted and the TV shows "click or press a key on the TV
  once" to turn sound on. To skip all that, start the TV browser with
  `--autoplay-policy=no-user-gesture-required` (Chrome and Edge; see the
  kiosk commands below): the TV then starts by itself, with sound.
- **Joining from a phone**: the TV's start screen and idle screen show a QR
  code (and the address) for phones to scan. Scanning it also starts the TV
  player (the code's address ends in `?start=1`); typing the address shown
  under it just joins. While a song plays, a small code shows in the top-right
  corner for 15 seconds every 2 minutes of the song (0:00, 2:00, 4:00…), then
  hides so it doesn't cover the video. On a phone, **Invite friends → Show QR** (Dashboard) shows a big
  QR code for others to scan; that one only joins, it doesn't start the TV. It uses this computer's network
  address, not `localhost`. If it picks the wrong one (e.g. with a VPN), set
  `KARAOKE_PUBLIC_URL=http://192.168.x.x:8000`.
- **Search YouTube by song name**: type a song name (instead of a link) in
  the add box and press *Search YouTube*. The top 30 results show with
  thumbnail, channel, length and views; **+ Add** opens the usual Add popup.
  Results marked *ready* were processed before and play straight away.
  Pasting a link still adds it directly. Search uses yt-dlp (no API key);
  live streams and videos over the length limit are left out, and a search is
  remembered for 10 minutes. If search stops working, update yt-dlp
  (`pip install -U yt-dlp` in `.venv`).
- **Music volume**: a slider with − / + (10% steps) and mute, on the phone
  Dashboard and in the TV's control bar; every phone and the TV share it, and
  it is remembered across songs and restarts (`data/player.json`). 100% is
  the TV device's own volume (it can turn the music down, not louder). On the
  TV the sound goes through Web Audio, so it also works when the TV page runs
  on an iPhone/iPad (which ignore a page's normal volume setting); browsers
  without Web Audio use the normal media volume.
- **Key change** (♭ and ♯ on the phone's Remote tab): lowers or raises the song
  on the TV by a semitone per tap, up to 6 each way, while it plays and
  without changing its speed. Tap *Key +2* between the buttons to go back to the
  original key; every new song starts in its own key. Nothing is prepared
  again and the saved files don't change. The singing score follows the new key.
  - The TV page shifts the sound live, so it first takes a short speed test
    when it opens. On a computer that is too slow the buttons are hidden, and
    they also go away if the sound starts breaking up while a key is on.
    The server's log says which: `key change works on this TV: speed test: uses
    2.3% of a processor core (limit 15%)`. Reload the TV page to test again.
  - Like the score, it needs the TV page opened **on the PC running the app,
    as `http://localhost:8000`** (browsers only allow live sound processing
    there or on HTTPS).
- **Singing score** (🎤 Score: on / off, on the TV bar and the phone
  Dashboard; Easy / Normal / Hard next to it). The TV page listens through the
  PC's microphone and compares the singer's pitch with the original singer's
  melody, line by line: a live pitch lane at the top of the TV (grey dashes
  = the melody, one per lyric word or Chinese character, two when the singer
  clearly holds two notes on it; faint thin dashes = singing without lyrics;
  dots = singer, green when on pitch), a short rating after each lyric line,
  and a score card (0-100, grade S-D, best score for the song) at the end.
  Octaves don't count (a woman can sing a man's song an octave up); words
  aren't checked. Scores are saved in `data/scores.json`.
  - The TV page must be opened **on the PC running the app, as
    `http://localhost:8000`**: browsers only allow the microphone on
    localhost (or HTTPS). Opened by its network address, the TV shows a
    message instead. Allow the microphone when the browser asks.
  - Use **Backing track** (with Original the mic would hear the original singer).
  - Speaker + mic in one box (e.g. a JBL PartyBox): the laptop mic hears the
    music too. The browser's echo cancellation removes most of it, and the
    rest is told apart by loudness (learned during instrumental parts) and by
    the music's own pitch. Best results: AUX cable rather than Bluetooth, mic
    echo/reverb effects low, music moderate, mic level up.
  - Each song needs a reference melody (`melody.json`, from the kept vocals,
    a few seconds per song; new songs get it automatically). Songs processed
    before the vocals were kept need vocal removal again (a few minutes, in
    the background after other work; lyrics stay as they are): **Prepare
    all** on the Singing score card does every song, and an older song played
    with scoring on is prepared for next time.
- **Phone layout**: four tabs at the bottom. **Dashboard**: what's on the TV,
  Start, Pause, Original / Backing track, Lyrics on/off and size, music
  volume, TV fullscreen, Skip, and *Invite friends* (QR code). **Playlist**: add a song
  (search by name, or paste a link) and the queue. **History**: search and re-add or
  delete songs. The phone remembers the last tab.
- **Phones and tablets always get the phone view** (add songs + remote control),
  never the player. Add `?tv` to the address to use a tablet as the screen, or
  `?remote` to force the phone view on a PC.
- The phone's *On the TV* card has Pause / Resume, Original / Backing track,
  Lyrics on/off, TV fullscreen and Skip (tap twice); it is always shown, even with nothing playing. These settings are
  shared by the TV and all phones: change them anywhere and the TV follows
  within a second.
- **TV fullscreen**: browsers only allow real fullscreen from a click on the TV
  page itself, so from a phone the TV switches to a full-window view (video
  fills the browser, panels hidden). Put the TV browser in fullscreen once with
  **F11**, or start it in kiosk mode (`msedge --kiosk http://localhost:8000
  --edge-kiosk-type=fullscreen --autoplay-policy=no-user-gesture-required`, or
  `chrome --kiosk --autoplay-policy=no-user-gesture-required http://localhost:8000`),
  and it looks exactly like fullscreen. On the TV: **F** toggles, **Esc**
  exits, or double-click the video.

### Hits by year (Hong Kong / Taiwan / US / UK)

On a phone, **Add songs → Hits** lists the hit songs of each year: pick 香港 HK, 台灣 TW, US or UK,
then a year (‹ › step through the years), or type in the box to find a song or singer in
every year. Tap a song to search YouTube for it, then **+ Add** as usual.

The lists ship with the app in `app/hits.json` (no internet needed to browse them). They are
compiled from Chinese and English Wikipedia (CC BY-SA 4.0):

- Hong Kong: RTHK 十大中文金曲 (1978–) and TVB 勁歌金曲 (1982–2020)
- Taiwan: 金曲獎 年度歌曲 nominees (1989–1995, 2005–) and 中華音樂人交流協會 年度十大單曲 (1997–2021).
  There is no Taiwan list before 1989 or for 1996.
- US: the top 20 of the Billboard Year-End Hot 100, 1976–2025 (English Wikipedia,
  "Billboard Year-End Hot 100 singles of <year>").
- UK: the top 20 year-end best sellers of the Official Charts, 1976–2025 (English Wikipedia,
  "<year> in British music" or "<year> in British music charts").

US and UK songs are listed in chart order (#1–#20), with a link to that year's Wikipedia page.

To refresh them: `python tools/build_hits.py` (standard library only; needs internet).
`--regions us,uk` rebuilds only those regions and keeps the others; it also picks up the
next year once Wikipedia has its year-end list.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `KARAOKE_DOWNLOAD_WORKERS` | 2 | songs downloading at the same time |
| `KARAOKE_MODEL_WORKERS` | 1 | songs on the AI models at the same time (2–3 on a big GPU) |
| `KARAOKE_WHISPER_MODEL` | small | tiny / base / small / medium / large-v3 |
| `KARAOKE_SEPARATOR` | mdx | mdx (OpenVINO, Intel CPU/GPU) or demucs (PyTorch, best with NVIDIA) |
| `KARAOKE_MDX_MODEL` | Kim_Vocal_2 | or UVR-MDX-NET-Voc_FT |
| `KARAOKE_MDX_DEVICE` | auto | auto (GPU if it passes a check, else CPU) / GPU / CPU |
| `KARAOKE_DEMUCS_MODEL` | htdemucs | used when `KARAOKE_SEPARATOR=demucs` |
| `KARAOKE_DEMUCS_OVERLAP` | 0.1 | chunk overlap for Demucs (old setting was 0.25) |
| `KARAOKE_DEVICE` | auto | PyTorch device for Whisper and Demucs: auto / cuda / cpu |
| `KARAOKE_MAX_DURATION` | 600 | reject videos longer than this (seconds) |
| `KARAOKE_MAX_HEIGHT` | 720 | video resolution to download |
| `KARAOKE_MOCK` | 0 | 1 = fake stages for testing |
| `KARAOKE_LASTFM_KEY` | (none) | optional free Last.fm key: top songs from Last.fm when Deezer finds none |

Pick the language in the form when you know it. Cantonese (`yue`) works properly
only with `large-v3`. Smaller models have no Cantonese setting, so the app
transcribes Cantonese songs as Chinese with them (Chinese characters, with
more wrong characters than `large-v3`). On CPU, `large-v3-turbo` is a good middle ground: much
faster than `large-v3` and far better than `small`.

## How it works

**Processing several songs at once (`app/jobs.py`).**
- *Cache and dedup:* each song is keyed by its YouTube video ID. Finished songs
  stay in `data/<id>/` and are reused instantly, even after a restart. A request
  for a song that is already in progress attaches to the existing job.
- *Two queues, two worker pools:* downloads (network-bound) and model work
  (GPU/CPU-bound) have separate pools, so songs overlap like an assembly line.
  While one song is on the GPU, the next ones are downloading.
- *Priority:* a song's position in the playlist is its priority. The song about
  to play is always processed first, and moving a song up re-prioritises it.
- Models are loaded once and shared by the worker threads. The heavy libraries
  release Python's GIL, so the threads really run in parallel.

**Keeping audio in sync.** The model audio is extracted from the *same* mp4
the browser plays, so the instrumental lines up sample-for-sample. In
backing-track mode the video is muted and the instrumental plays alongside,
with its position corrected whenever it drifts more than 80 ms from the video.

**Lyrics.** Whisper runs on the *isolated vocals* (far more accurate than on
the full mix) with word timestamps and voice-activity filtering. Long segments
are split into karaoke-sized lines at pauses. Use the − / + buttons if the
lyrics run early or late.

**Correct lyric text (LRCLIB / pasted).** Whisper often mishears sung
Cantonese, but its *timing* is good. So after Whisper, the song is looked up
on [LRCLIB](https://lrclib.net) (free, open lyrics database, no API key),
using the video title. If an entry clearly belongs to the song (same song
name, and the singer is in the title or the length matches), its text is
lined up character by character with what Whisper heard: characters count as
the same when they are written the same (Simplified = Traditional) or *sound*
the same in Cantonese (Jyutping), so most of Whisper's homophone mistakes
still give exact timing. Characters in between are spread evenly; LRCLIB's
line timestamps (shifted to the video) place lines Whisper missed. If under
20% of the text matches the singing, it's treated as the wrong song and
Whisper's lyrics stay.

**AI lyrics language (Cantonese model).** In the Add popup, lyrics found
online come first: enter the song name and the language choice is hidden. With
the name box empty, the popup shows the language the AI writes the lyrics in:
Auto-detect, Cantonese, Mandarin, English, Japanese, Korean (remembered per
phone; still used for the timing when a name is given). **Cantonese** songs use a Whisper model trained on
Cantonese, `alvanlii/whisper-small-cantonese` (same size and speed as
`small`; downloaded once, about 500 MB, on first use). Change it with
`KARAOKE_WHISPER_MODEL_CANTONESE`:
`JackyHoCL/whisper-large-v3-turbo-cantonese-yue-english-ct2` (most accurate,
handles English mixed in, about 3-5x slower on a CPU) or `large-v3-turbo`
(standard model); empty = use the main model. If the Cantonese model can't be
loaded, the main model is used. Both models stay loaded once used.

**Redo AI lyrics**: the Lyrics window has *Redo the AI lyrics as …* to run
the lyrics step again in another language, on the saved vocals (no new
download or vocal removal). Lyrics found online or pasted keep their words and
get timed with the new AI result. Songs processed before the vocals were kept
get them back first by separating the downloaded video again (a few minutes;
the backing track is left as it is).

Adding a song that is already in the library (History, or a search result
marked *ready*) shows **Redo lyrics** in the Add popup. Ticked, the song's
lyrics are redone with the popup's options: AI lyrics language, duet tags on or
off, and the lyrics name (a new name looks the lyrics up online again first;
without one, lyrics found online or pasted before are kept and re-timed).

Video titles are often too messy to find the song. The **Add** popup has an
optional *Song name for finding lyrics* box (e.g. `富士山下 陳奕迅`, song
name then singer): that name is searched first and trusted. It is also tried
as song name + singer (both ways round) and in Traditional characters, and is
remembered for the song. Adding a song that was processed before with a name
looks its lyrics up again straight away (if it still has the AI's lyrics).

To fix any song by hand: **Lyrics** in History, or **Fix lyrics** on the
phone Dashboard (song on the TV). It shows LRCLIB results for the song (edit
the search if needed), or paste lyrics from anywhere (plain lines, or LRC with
`[mm:ss.xx]` times), then **Save & sync**. The TV picks up the new lyrics
within a second, duet M/F tags are redone, and *Use the AI's lyrics instead*
switches back (Whisper's result is kept in `whisper.json`). Set
`KARAOKE_LYRICS_ONLINE=0` to turn the automatic lookup off.

## API

| Method | Path | |
|---|---|---|
| POST | `/api/queue` | `{url, language?, singer?, skip_lyrics?, duet?, lyrics_query?, redo_lyrics?}` add to playlist (`url` may be a bare video ID) |
| POST | `/api/next` | finish current song |
| POST | `/api/player` | `{mode?: "inst"\|"orig", show_lyrics?, fullscreen?, paused?, lyrics_scale?, volume?: 0-100, muted?, scoring?, score_level?: "easy"\|"normal"\|"hard", key?: -6 to 6, started?}` TV audio mode / lyrics / fullscreen / pause / lyrics size / music volume / singing score / key change in semitones |
| POST | `/api/playlist/{i}/remove`, `/top` (play next), `/up` (one place up) | edit playlist (`?video_id=` guards against a changed list) |
| GET | `/api/state` | playlist + queue status (the pages use this only when the live socket is down) |
| WS | `/ws` | live updates: the same state, pushed whenever it changes (plus `ping` every 10 s when idle) |
| POST | `/api/process` | `{url, language?, priority?, skip_lyrics?}` process without the playlist |
| GET | `/api/join`, `/qr.svg?start=1\|0` | address phones should open, and its QR code (start=1 also starts the TV) |
| GET | `/api/search?q=...&limit=30` | YouTube search: `[{video_id, title, channel, duration, views, thumbnail, ready, in_playlist}]` |
| GET | `/api/lyrics/{id}` | current lyrics as text + where they came from |
| GET | `/api/lyrics/{id}/search?q=` | LRCLIB results for the song (best first) |
| POST | `/api/lyrics/{id}/voices` | `{voices: ["M"|"F"|"B"|null, ...]}` singer tags fixed by hand (B = both) |
| POST | `/api/lyrics/{id}/redo` | `{language?}` run the AI lyrics again (`yue` = Cantonese model, empty = auto) |
| POST | `/api/lyrics/{id}` | `{text?}` paste, `{lrclib_id?}` use an LRCLIB entry, or `{use_ai: true}` |
| GET | `/api/singers?q=&region=&offset=` | singer list (stored locally) |
| POST | `/api/singers/update` | download the singer list again, refresh opened singers' songs (background); progress: `GET /api/singers/status` |
| GET | `/api/lists` · POST `/api/lists` `{name}` · DELETE `/api/lists/{id}` | your singer lists |
| POST | `/api/lists/{id}/singers` `{mbid}` or `{name}` · DELETE `/api/lists/{id}/singers/{mbid}` | add (from MusicBrainz, or by hand) / remove a singer |
| GET | `/api/singers?list={id}` | the singers of one list |
| GET | `/api/singers/online?q=` · POST `/api/singers/add` `{mbid}` | look a singer up on MusicBrainz / add it to the list |
| GET | `/api/singers/{mbid}/songs?refresh=` | a singer's songs (fetched from MusicBrainz the first time) |
| GET | `/api/melody/{id}` | reference melody for scoring (`status`: ready / preparing / needs_prepare); POST `/api/melody/{id}/prepare` makes it |
| GET | `/api/score/status` · POST `/api/score/prepare-all` | how many songs are ready for scoring / prepare them all (background) |
| POST | `/api/scores` · GET `/api/scores?video_id=` | save a score / best scores for a song (or the latest) |
| GET | `/api/history` | every downloaded song, most recently played first |
| DELETE | `/api/songs/{id}` | delete a song's files for good |
| GET | `/api/jobs`, `/api/jobs/{id}` | job status |
| GET | `/media/{id}/video.mp4`, `instrumental.mp3`, `lyrics.json` | results |

## Not included (next steps)

- Rooms with QR codes; this prototype has one shared room.
- Pitch line and scoring: run a pitch tracker (torchcrepe / librosa.pyin) over
  the vocals in the model stage, and compare it with the singer's microphone.
- Redis-backed queue and separate worker machines for scale-out.

## Legal note

Downloading from YouTube is against YouTube's Terms of Service, and songs,
lyrics and videos are copyrighted. Keep this to personal experiments.
