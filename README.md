# musicbox

Drop a YouTube video or playlist link, and the file lands in a folder on your NAS — already inside
your SMB share, so your phone, player, or iPod sees it immediately.

Runs as a **TrueNAS SCALE custom app** (Docker), and also runs anywhere Docker or plain Python runs.

```
YouTube link ──▶ musicbox (web UI / iOS share sheet)
                     │  yt-dlp + ffmpeg, tags + cover art
                     ▼
/mnt/<pool>/Music/youtube   ← your existing SMB share
     │                │
     ├─ iPhone/iPad: Files app (SMB or WebDAV)
     └─ iPod / players / Plex: same folder over SMB
```

---

## Install on TrueNAS SCALE (24.10 Electric Eel or newer)

### 1. Make sure the target folder exists

Your SMB share `Music` maps to a dataset, e.g. `/mnt/tank/Music`. The app writes into
`/mnt/tank/Music/youtube`.

- TrueNAS UI → **Datasets** → check/create the `youtube` child dataset.
- Give the TrueNAS **apps** user write access (uid/gid **568**):
  **Datasets → youtube → Permissions (Edit ACL)** → add `apps` with **Write**,
  or in the TrueNAS shell: `chown -R apps:apps /mnt/tank/Music/youtube`
- Also create a small state folder: `mkdir -p /mnt/tank/apps/musicbox`

### 2. Install the app from YAML

**Apps → Discover Apps → ⋮ (three dots) → Install via YAML**

- **Name**: `musicbox` (lowercase, must start with a letter)
- **Custom Config**: paste the contents of [`truenas/compose.yaml`](truenas/compose.yaml)
- **Save**

Edit these three values before pasting:

| Value | What to set |
| --- | --- |
| `MUSICBOX_TOKEN` | a long random string — the web UI and WebDAV password |
| `/mnt/tank/Music/youtube` | your real dataset path (Shares → SMB → *Music* shows it) |
| `TZ` | your timezone |

### 3. Open it

Apps installed via YAML get no Web UI button, so go straight to:

```
http://<truenas-ip>:8756
```

The app prompts for the token on first load.

---

## Using it

**Fetch** — paste one or more URLs (one per line), or flip on *Search YouTube* and type a song name.
Pick destination, format, bitrate, then **Add to queue**. *Look up first* shows what a playlist
contains before you commit.

**Queue** — live per-track progress, speed, ETA, log, cancel/retry.

**Library** — browse and search the destination, preview in the browser, save or delete files.

**Playlists** — follow a playlist URL; musicbox re-checks it on an interval and downloads only what
is new. Each destination has its own download archive, so re-fetching is always safe.

**Settings** — defaults, folder template, destinations (with writability/free-space checks),
token, and *Update yt-dlp* (YouTube breaks extractors regularly; this fixes it without a rebuild).

### Formats

| Format | Notes |
| --- | --- |
| `m4a` (AAC) | **recommended for iPhone/iPod** — cover art, small, plays everywhere in iOS |
| `mp3` | universal, works on older iPods and car stereos |
| `opus` | smallest, but iOS support is patchy |
| `flac` / `wav` | transcodes from a lossy source — bigger files, no quality gain |
| `copy` | keeps whatever YouTube served (often m4a, sometimes opus/webm) |

Naming template tokens: `{artist} {album} {title} {track} {year} {id} {playlist} {uploader}`.
Missing fields fall back sensibly (album → playlist name → channel).

---

## Getting it onto your devices

**Already done for SMB clients.** The destination is inside your `Music` share, so anything that
speaks SMB sees files the moment they land — including iPods mounted in disk mode, and Plex or
Jellyfin if you point a music library at that folder.

**iPhone / iPad without a sync step** — Files app → **⋯ → Connect to Server → WebDAV**:

```
http://<truenas-ip>:8756/dav
username: anything        password: your MUSICBOX_TOKEN
```

Files streams and downloads from there, and the built-in player handles m4a/mp3.

**iOS Shortcut (share sheet → download)** — the nicest way to use this from your phone:

1. Shortcuts → new shortcut → **Get Input from Share Sheet** (Text/URLs)
2. **Get Contents of URL** → `http://<truenas-ip>:8756/api/fetch?url=` + *Share Sheet Input*
   (add `&token=<your token>` to the URL, or set the `X-Access-Token` header)
3. **Show Result** so you see the job id
4. Turn on **Show in Share Sheet** and name it “Download to NAS”

Now any YouTube link you share from Safari, an app, or Messages gets fetched to the NAS.
Tip: enable *Run Immediately* in the share-sheet options.

---

## Configuration reference

Environment variables (set in the compose file) override `config.yaml` in the data dir, which the
web UI writes to.

| Variable | Default | Meaning |
| --- | --- | --- |
| `MUSICBOX_HOST` | `0.0.0.0` in Docker | bind address |
| `MUSICBOX_PORT` | `8756` | web UI / API / WebDAV port |
| `MUSICBOX_TOKEN` | — | access token; empty disables auth (only safe on loopback) |
| `MUSICBOX_DATA` | `/data/state` | queue, history, download archive, config |
| `MUSICBOX_LIBRARY` | `/data/music` | default download destination |
| `MUSICBOX_DESTINATIONS` | from library | JSON list of `{id,name,path,retention_days,smb}` |
| `MUSICBOX_FORMAT` | `m4a` | default output format |
| `MUSICBOX_QUALITY` | `192` | default bitrate |
| `MUSICBOX_NAMING` | `{artist}/{album}/{title}` | folder/file template |
| `MUSICBOX_CONCURRENCY` | `2` | parallel downloads |
| `MUSICBOX_NORMALIZE` | `false` | EBU-style loudness normalisation |
| `MUSICBOX_SMART_TAGS` | `true` | split “Artist - Title” titles into tags |
| `MUSICBOX_EMBED_THUMBNAIL` | `true` | embed cover art |
| `MUSICBOX_SPLIT_CHAPTERS` | `false` | split chaptered mixes into separate tracks |
| `MUSICBOX_SKIP_EXISTING` | `true` | use the per-destination download archive |
| `MUSICBOX_MAX_ITEMS` | `0` | cap playlist items (0 = unlimited) |
| `MUSICBOX_COOKIEFILE` / `MUSICBOX_COOKIES_BROWSER` | — | for private/age-gated playlists |

API docs: `http://<truenas-ip>:8756/api/docs`.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Destination shows *not writable* | give uid 568 (`apps`) write access to the dataset ACL |
| Destination shows *not a mount* | the host path isn't mounted into the container — check the volume line |
| Downloads fail after working for weeks | YouTube changed something → **Settings → Update yt-dlp**, then restart the app |
| `No supported JavaScript runtime` in a job log | the image must contain `deno` and `yt-dlp-ejs` (both are in the Dockerfile) |
| Age-gated / private playlist fails | set `MUSICBOX_COOKIEFILE` to an exported `cookies.txt` mounted into the container |
| Re-adding a track does nothing | it is already in that destination's archive — delete the line from `MUSICBOX_DATA/archive/<dest>.txt`, or use another destination |
| Want HTTPS | put it behind your existing reverse proxy, or use TrueNAS Connect |

---

## Run it anywhere else

```bash
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
MUSICBOX_LIBRARY=~/Music/picks MUSICBOX_TOKEN=$(openssl rand -hex 16) ./.venv/bin/python -m musicbox
```

or: `docker build -t musicbox . && docker run -p 8756:8756 -e MUSICBOX_TOKEN=... -v /music:/data/music musicbox`

---

## A note on rights

The tool itself is neutral, but downloading YouTube audio is against YouTube's Terms of Service and
can infringe copyright depending on what you grab and where you live. Keep it to content you own,
freely licensed material, or uses that are lawful for you.
