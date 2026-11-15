# zm-find-motion-in-region

Find [ZoneMinder](https://zoneminder.com/) events that contain motion (image
changes) inside an **arbitrary rectangular region of the frame** — a region that
is *not* configured as a ZoneMinder zone.

ZoneMinder only scores motion inside the zones you've set up in advance. If you
need to answer a question after the fact — *"did anything move in **that** corner
of camera 6 between Monday and Wednesday?"* — the stored alarm scores won't help,
because no zone covered that corner. This tool re-analyzes the recorded
frames of each event, crops them to a Region Of Interest (ROI) you specify, and
reports events where the pixels inside that ROI changed.

It is configuration-driven: no server URLs, usernames, passwords, or other
site-specific values are baked into the code.

---

## How it works

1. Authenticates to the ZoneMinder web API (token auth, ZM 1.34+).
2. Lists events matching a monitor and time window.
3. For each event, reads its frames — from a local copy of the events
   directory if you have one (`--events-dir`), either as per-frame JPEGs or by
   decoding the event's video file, otherwise downloading them via the `zms`
   streaming CGI — iterating the event's full frame range (see "ZoneMinder
   frame quirks" below).
4. Crops every frame to your ROI, converts to grayscale, and computes the
   absolute pixel difference between consecutive frames *inside the ROI only*.
5. Flags events where the fraction of changed ROI pixels exceeds a threshold,
   and reports them sorted by peak change.

Because it works off the stored frames, **it can only analyze events whose
recordings still exist on the server.** Events that ZoneMinder has already
purged (or that were lost to a disk failure) have no frames to analyze.

### ZoneMinder frame quirks (and how this tool handles them)

Getting complete, accurate frame coverage out of ZoneMinder is surprisingly
fiddly; this tool deals with three real behaviors observed on live installs:

- **Sparse frame metadata.** The API's per-event `Frame[]` list only contains a
  record for each *interesting* frame (alarm frames plus a little context) and
  collapses the rest into sparse "Bulk" records — it is **not** a complete frame
  list. Driving analysis off it would skip most of the recording. Instead, for a
  full (`all`) scan this tool iterates the real `1..N` frame range (`N` = the
  event's declared frame count), fetching each frame by number.
- **Black "Failed getting frame" placeholders.** When `zms` cannot extract a
  frame it still returns HTTP 200 with a valid JPEG — a near-black image reading
  *"Failed getting frame"*. Treated naively, the jump from a real frame to this
  black image looks like ~100% motion. The tool detects and skips these (see
  `--blank-mean` / `--blank-std`).
- **Out-of-range frame clamping / static duplicates.** Asking `zms` for a frame
  number past the end of an event returns a copy of an existing frame, and a
  genuinely static scene yields consecutive identical frames. Either way,
  byte-identical consecutive frames carry no motion, so the tool skips them.

The `scan` output reports how many frames were skipped as blank / duplicate so
you can see what happened.

---

## Requirements

- Python 3.9+
- A ZoneMinder server running **1.34 or newer** (token-based API auth).
- API + streaming (`/cgi-bin/zms`) reachable from where you run this.
- Python packages in `requirements.txt` (`requests`, `Pillow`, `numpy`, and
  `av`). [PyAV](https://pyav.basswood-io.com/) (`av`) is only imported when an
  event has to be decoded from its local video file (see
  [Video-only event directories](#video-only-event-directories)); its wheels
  bundle FFmpeg, so no system FFmpeg is needed.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## Configuration

Copy the example config and fill in your details:

```bash
cp zm_config.example.json zm_config.json
$EDITOR zm_config.json
```

```json
{
  "base_url": "https://zoneminder.example.com",
  "username": "your-zm-user",
  "password": "your-zm-password",
  "verify_ssl": true,
  "timeout": 30
}
```

| Key          | Meaning                                                                                          |
|--------------|--------------------------------------------------------------------------------------------------|
| `base_url`   | Root URL of your ZM web install, **no trailing slash**. If ZM lives under `/zm`, include it (e.g. `https://host/zm`). If it's served at the web root, omit it. |
| `username`   | A ZoneMinder user with API + view permissions. **Omit** if your install has authentication disabled (`ZM_OPT_USE_AUTH` off) — see below. |
| `password`   | That user's password. Omit alongside `username`.                                                 |
| `verify_ssl` | Set to `false` only for self-signed certs you trust (insecure).                                  |
| `timeout`    | Per-request timeout in seconds.                                                                  |
| `cache_dir`  | Optional. Directory for the on-disk frame cache (see [Frame cache & resuming](#frame-cache--resuming)). Leave `""` to disable, or override per-run with `--cache-dir`. |
| `events_dir` | Optional. Local copy of ZoneMinder's events tree (see [Reading frames from a local events tree](#reading-frames-from-a-local-events-tree)). Leave `""` to disable, or override per-run with `--events-dir`. |

### Installs without authentication

If ZoneMinder is running with `ZM_OPT_USE_AUTH` off, leave `username` and
`password` out of the config entirely; the tool then talks to the API and `zms`
without a token instead of failing on a login the server doesn't want:

```json
{
  "base_url": "http://zoneminder.example.com",
  "events_dir": "/mnt/zm-events"
}
```

`test-connection` tells you which mode it's in.

`zm_config.json` is git-ignored so you won't accidentally commit credentials.
You can also point at a different file with `--config path.json` or the
`ZM_CONFIG` environment variable.

> **Path-prefix note:** This tool talks to `{base_url}/api/...` and
> `{base_url}/cgi-bin/zms`. Many installs (and reverse-proxied ones) serve these
> at the web root rather than under `/zm/`. Put whatever prefix your install
> actually uses into `base_url`.

---

## Quick start

```bash
# 1. Confirm your config works (credentials, if any, and the events dir).
python zm_motion.py test-connection

# 2. Find candidate events for the camera + time window.
#    Times are in the ZoneMinder SERVER's local timezone.
python zm_motion.py list-events --monitor 6 \
    --start "2026-04-29 00:00:00" --end "2026-05-06 10:00:00"

# 3. Grab a reference frame so you can pick ROI coordinates.
python zm_motion.py save-frame --event 123456 -o ref.jpg

# 4. Pick the ROI by dragging a box on that frame; it prints the --region flag.
python zm_motion.py pick-region --image ref.jpg
#    No display? See "Finding your ROI coordinates" below.

# 5. Scan the time window for motion inside that ROI, passing the --region
#    string pick-region printed.
python zm_motion.py scan --monitor 6 \
    --start "2026-04-29 00:00:00" --end "2026-05-06 10:00:00" \
    --region 800,450,300,200

# 6. Turn the numbers back into pictures you can flip through.
python zm_motion.py --cache-dir /big/disk/zm-cache matches \
    --results results.json --min-fraction 0.02 --top 200
```

---

## Finding your ROI coordinates

The ROI is given as `X,Y,W,H` in **pixels**, where `X,Y` is the top-left corner
(origin is the top-left of the frame) and `W,H` are width and height.

### The easy way: `pick-region`

```bash
python zm_motion.py save-frame --event 123456 -o ref.jpg
python zm_motion.py pick-region --image ref.jpg
```

Opens the frame in a window. Drag a rectangle, press **ENTER**, and it prints
the flag ready to paste:

```
Region: 500x400 px at (700, 300)

  --region 700,300,500,400
```

- **ENTER** accepts, **R** resets, **ESC** cancels (exit status 1, nothing printed).
- Frames bigger than your screen are shown scaled down; the coordinates printed
  are always in **source** pixels, so a 4K frame picked on a laptop still gives
  you real coordinates.
- `--region X,Y,W,H` pre-loads an existing box so you can refine it instead of
  starting over.
- `-o preview.jpg` also writes the annotated frame.
- Uses Tkinter, which ships with Python — no extra dependency. If your Python
  was built without it, install `python3-tk` (Debian/Ubuntu) or
  `python3-tkinter` (Fedora).

### Without a display

`pick-region` needs a GUI, so over a plain SSH session use `ssh -X`, or copy the
frame to a desktop machine, or fall back to reading the coordinates by hand:

1. `save-frame` a representative frame to a JPEG.
2. Open it in any image editor (GIMP, Preview, even a browser with dev tools)
   and read off the pixel coordinates of the rectangle you want. GIMP shows the
   pointer position in pixels in its bottom-left status bar.
3. Use `annotate-region` to draw your guess back onto the frame and eyeball it:
   ```bash
   python zm_motion.py annotate-region --image ref.jpg --region 800,450,300,200 -o roi.jpg
   ```
4. Adjust and repeat until the red box sits where you want.

Make sure the ROI fits within the frame; `annotate-region` warns you if it
extends past the image bounds (it will be clipped during analysis).

---

## Tuning detection

`scan` has two knobs that control sensitivity:

| Flag                | Default | Effect                                                                                   |
|---------------------|---------|------------------------------------------------------------------------------------------|
| `--pixel-threshold` | `25`    | How different (0–255 grayscale) a pixel must be between two frames to count as "changed". Lower = more sensitive to subtle changes/noise; higher = only strong changes. |
| `--min-fraction`    | `0.02`  | What fraction (0–1) of the ROI's pixels must change in a single frame-pair to flag the event. `0.02` = 2% of the ROI. |

Two more flags control performance vs. thoroughness:

| Flag             | Default | Effect                                                                                  |
|------------------|---------|-----------------------------------------------------------------------------------------|
| `--frame-type`   | `all`   | `all` examines the event's full frame range; `alarm` only examines ZM-flagged alarm frames (faster, but biased toward whatever zones *were* configured — usually you want `all` for non-zone regions). |
| `--sample-every` | `1`     | Examine only every Nth frame. `--sample-every 3` is ~3× faster but may miss brief motion. Each frame is a full-resolution JPEG fetched over HTTP (~0.5–1s each), so this is the main speed lever for long events. |

Two advanced flags control the black-placeholder detector (see "ZoneMinder
frame quirks"). You rarely need to touch these:

| Flag           | Default | Effect                                                                          |
|----------------|---------|---------------------------------------------------------------------------------|
| `--blank-mean` | `6.0`   | A frame is treated as the "Failed getting frame" placeholder and skipped if its mean brightness is below this **and** its std is below `--blank-std`. Set `0` to disable placeholder skipping entirely. |
| `--blank-std`  | `10.0`  | The standard-deviation half of the blank test. Requiring low std as well as low brightness prevents a genuinely dark-but-textured night frame from being discarded. |

**Recommended workflow for tuning:** pick one event you *know* has the motion
you care about and one you know doesn't, run `scan --event <id> --verbose` on
each, and look at the per-frame percentages. Set `--min-fraction` between the two.

```bash
python zm_motion.py scan --event 123456 --region 800,450,300,200 --verbose \
    --json-out results-tune.json --force
```

(`--json-out results-tune.json --force` keeps these throwaway runs from tripping over,
or overwriting, the `results.json` of a real scan.)

### The results file

`scan` records the peak metric for **every** event (not just the flagged ones)
in `results.json`, or the path given with `--json-out`. The file is rewritten
after each event, atomically, so a scan that's killed, crashes or loses its SSH
session keeps everything finished so far.

- `--resume` continues a scan: events already in the file are skipped, and
  events that errored are retried. Ctrl-C prints this hint too. The file
  records the settings that shape a result (`--region`, `--pixel-threshold`,
  `--frame-type`, `--sample-every`, `--blank-mean`, `--blank-std`, `--scale`),
  and `--resume` refuses if any differ. Changing the event selection (e.g. a
  later `--end`) is fine: only the new events get scanned.
- If the file already exists, `scan` refuses to start without `--resume` or
  `--force` (overwrite), so one scan can't clobber another.
- `--min-fraction` only affects the printed summary, so re-filter with
  `matches --min-fraction` instead of re-scanning.

---

## Frame cache & resuming

Downloading frames is by far the slowest part of a scan (each frame is a
full-resolution JPEG fetched over HTTP, ~0.5–1s each), and a large time window
can be **hundreds of thousands** of frames. To make big jobs practical and
interruptible, the tool can cache frames on disk.

Point it at a cache directory — either `--cache-dir PATH` (global flag, goes
*before* the subcommand) or `"cache_dir"` in the config:

```bash
# Pre-download every frame in the window into the cache (resumable, 8 at a time):
python zm_motion.py --cache-dir /big/disk/zm-cache download \
    --monitor 1 --start "2026-06-07 14:00:00" --end "2026-06-07 22:00:00" \
    --workers 8

# Then scan — frames are read from disk, so this is fast and re-runnable:
python zm_motion.py --cache-dir /big/disk/zm-cache scan \
    --monitor 1 --start "2026-06-07 14:00:00" --end "2026-06-07 22:00:00" \
    --region 1488,604,136,223
```

How it works:

- Frames are stored as `<cache-dir>/<event_id>/<frame_id>.jpg`. Writes are
  atomic (`.tmp` then rename), so an interrupted download never leaves a partial
  file that a later run would trust.
- `fetch_frame` reads the cache first; any command (`scan`, `save-frame`,
  `download`) that needs a cached frame loads it from disk instead of the network.
- **Resuming:** re-running `download` (or `scan`) skips frames already on disk,
  so an interrupted run picks up where it left off — only the missing frames are
  fetched. (`scan --resume` goes further and skips whole events already in the
  results file; see [The results file](#the-results-file).)
- `download` and `scan` should use the **same** `--frame-type` / `--sample-every`,
  or just download at the default (full coverage) so any later scan sampling is
  already cached. If a scan needs a frame that isn't cached, it simply downloads
  (and caches) it on the fly.
- Disk use: full-res JPEGs run ~600 KB each, so budget accordingly (e.g. ~600 MB
  per 1000 frames). The cache is plain files — delete the directory (or a single
  `<event_id>/` subdir) to reclaim space.

Without a cache dir the tool behaves as before: frames are fetched into memory,
used once, and discarded (nothing persists between runs).

### Downloading in parallel

`download` fetches `--workers` frames at a time (default `4`). Frame fetches are
almost entirely latency — request, wait for `zms` to decode one JPEG, receive —
so parallelism is close to a linear speedup on the wall clock.

Each concurrent request spawns a **`zms` process on the ZoneMinder server**, so
this trades server load for your time. `8` is reasonable on a healthy box; back
off if the ZM UI gets sluggish or you start seeing errors. `--workers 1` restores
fully serial downloading.

Progress is still reported per event, in order, however many workers are running
— results are consumed in submission order, so a fast later event never jumps the
line in the log. A frame that fails (HTTP 500, connection reset, non-JPEG body)
is counted as an error and skipped, never cached, so a later run retries it.

`scan` itself is deliberately single-threaded: it diffs *consecutive* frames, so
it has to see them in order. The intended pattern for a big job is a parallel
`download` to fill the cache, then a `scan` that reads from disk.

### Fetching at reduced scale

The global `--scale PCT` flag (default `100`) asks `zms` to render frames at a
percentage of source resolution. `--scale 50` is roughly a 4× reduction in bytes
and decode time, which matters a lot across hundreds of thousands of frames.

```bash
python zm_motion.py --cache-dir /big/disk/zm-cache --scale 50 download \
    --monitor 1 --start "2026-06-07 14:00:00" --end "2026-06-07 22:00:00" --workers 8
```

Two things to keep straight:

- **ROI coordinates are in scaled pixels.** At `--scale 50` every coordinate
  halves, so a full-size ROI of `1488,604,136,223` becomes `744,302,68,111`. The
  simplest way to avoid arithmetic errors is to pass the same `--scale` to
  `save-frame`, pick the ROI off *that* image, and use the same `--scale` for
  `scan`.
- **Scaled frames are cached separately.** They're stored as
  `<frame_id>@<scale>.jpg`, so a 50%-scale download can never be silently served
  to a full-scale scan. Full-size frames keep the plain `<frame_id>.jpg` name, so
  caches created before this flag existed stay valid.

Downscaling also lowers sensitivity slightly — fine detail is averaged away
before the diff — so re-tune `--min-fraction` if you switch scales mid-campaign.

---

## Reading frames from a local events tree

If you have ZoneMinder's events directory available locally — an NFS/SMB mount,
a snapshot, a restored backup, or because you're running this *on* the ZM box —
point `--events-dir` at it and frames are read straight off disk. No HTTP, no
`zms` processes, no frame cache needed:

```bash
python zm_motion.py --events-dir /mnt/zm-events scan --monitor 6 \
    --start "2026-08-04 00:00:00" --end "2026-08-04 05:00:00" \
    --region 700,300,500,400
```

This is *much* faster than fetching, and for frame JPEGs it's the same pixels:
a local scan and an HTTP scan of the same event produce byte-identical diff
metrics. (Video-only events are decoded locally; see below.) Measured
against a 1920×1080 monitor over NFS, a 100-frame event took ~2.5 s locally
versus ~1 minute of frame fetches.

Point `--events-dir` at the directory that holds the **per-monitor
subdirectories** — the local equivalent of `/var/cache/zoneminder/events`:

```
/mnt/zm-events/
    6/                                  <- monitor id
        2026-08-04/                     <- event date
            1647875/                    <- event id
                00001-capture.jpg
                00001-analyse.jpg
                ...
```

Details:

- **All three ZM storage schemes work** (`Deep`, `Medium`, `Shallow`). The tool
  re-roots the server-side path ZoneMinder reports for each event
  (`FileSystemPath`) onto your local directory, so it doesn't matter that the
  server calls it `/var/cache/zoneminder/events` and you mounted it somewhere
  else. Older ZM APIs that don't report that path fall back to rebuilding it
  from the monitor, date, and event id.
- **`-capture.jpg` is used** — the raw recorded frame. If a monitor was
  configured to save only analysis JPEGs, the tool decodes the event video
  when there is one, since ZM writes `-analyse.jpg` only for alarm frames.
  With no video it falls back to `-analyse.jpg` and says so once: those images have ZoneMinder's motion boxes and zone
  outlines drawn onto them, which is genuine pixel change inside an ROI.
- **Monitors that store only video are decoded locally.** See
  [Video-only event directories](#video-only-event-directories).
- **Each event uses one source.** An event whose directory has frame JPEGs is
  read only from them (a missing JPEG counts as an unreadable frame, it is not
  fetched); a video-only event is read only from its video; an event that
  isn't in the tree at all, or whose directory has neither, goes through the
  cache and HTTP. So a partially mounted or partially pruned archive still
  works, and `download` only fetches the events that aren't local.
- **No frame cache is needed.** Frames read locally are not copied into
  `--cache-dir` — they're already files on disk. `matches` links straight at the
  events tree.
- **Not combinable with `--scale`.** Frames on disk are always full resolution,
  so mixing them with downscaled fetched frames would make ROI coordinates mean
  two different things. The tool rejects the combination rather than guessing.
- **Read-only is fine** — nothing is ever written to the events tree.

`test-connection` verifies the mount as well as the API, resolving a real event
and one of its frames so you find out immediately if the path is wrong:

```
$ python zm_motion.py --events-dir /mnt/zm-events test-connection
OK — reaching http://zoneminder.example.com without authentication
ZoneMinder version: 1.38.3, API: 2.0

Local events tree: /mnt/zm-events
  event 1677802 -> /mnt/zm-events/16/2026-08-12/1677802
  frame 1 -> /mnt/zm-events/16/2026-08-12/1677802/00001-capture.jpg
```

The API is still used to *list* events and their metadata — only the frame
images come from disk — so `base_url` is required either way.

### Where `scan` gets each event's frames

With `--events-dir` set, `scan` starts by saying where each event's frames will
come from:

```
  Frame sources for 120 event(s) (events tree /mnt/zm-events):
         0  local frame JPEGs
       117  local event video, decoded here (no frame JPEGs)
         3  over HTTP (cache, then zms)
            2 not found under the events tree, e.g. [1843825, 1843826]
  WARNING: 1 event(s) have a directory with neither frame JPEGs nor a
  *-video*.mp4 (e.g. event 1843811: /mnt/zm-events/7/2026-11-15/1843811);
  their frames will go over HTTP, one zms request per frame.
```

- **local frame JPEGs** — the fast path described above.
- **local event video** — the directory has no per-frame JPEGs, so the event's
  MP4 is decoded here, once, front to back.
- **over HTTP** — every frame is a separate `zms` request (with a cache dir, a
  cached frame is used instead). This is the slow path; if this count is large
  and you expected the events to be local, check the mount and the warnings
  under it.

### Video-only event directories

A monitor with JPEG saving turned off (`SaveJPEGs` = 0, video writer on) leaves
each event directory with just `<eventid>-video.mp4` (e.g.
`1843877-video.h264.mp4`) and, if enabled, `alarm.jpg` / `snapshot.jpg` — no
`NNNNN-capture.jpg` at all. The tool decodes that MP4 locally with PyAV, in a
single sequential pass per event, instead of asking `zms` for each frame (which
makes the *server* decode the video once per frame, over HTTP — days for a few
hundred events).

- **Frame mapping.** Decoded video frame *N* (counting from 1) is ZoneMinder
  `FrameId` *N*. This was checked on ZoneMinder 1.38 against events that store
  both JPEGs and video: across six events on four monitors, 3,490 of 3,496
  `-capture.jpg` frames (and all 36 `zms` frames sampled) matched the video
  frame at the same position better than the ones at ±1 or ±2; the other six
  were in near-static stretches where neighbouring frames differ only by noise. Matching by timestamp (video
  PTS against the `Delta` of the API's Frame records) agrees on most events but
  not all, because the first frame's PTS isn't always at `Delta` 0.
- **Frame count check.** If an event's video has a different number of frames
  than ZoneMinder's `Frames` count, `scan` warns: the position mapping may be
  off for that event. FrameIds past the end of the video count as unreadable.
- **Sensitivity differs from JPEG frames.** If ZoneMinder re-encodes the video
  (video writer "Encode"), the encoder smooths away pixel noise, so
  frame-to-frame differences are lower than with the `-capture.jpg` of the same
  frames: on the test install, per-frame curves matched closely (correlation
  above 0.99) but quiet-scene peaks were about half as high. Re-tune
  `--min-fraction` on video events rather than reusing a JPEG-derived value.
- **Grayscale conversion** goes through RGB and Pillow, the same as for JPEG
  frames, so `--pixel-threshold` and the blank-frame test mean the same thing.
- **`save-frame` and `matches`** decode the one frame they need. `matches`
  keeps it in the cache dir as `<cache-dir>/<event_id>/<frame_id>-video.jpg`
  (named apart from `zms` frames) and links to it, or, with no cache dir,
  writes it as a real file in the output directory (see
  [the `matches` command](#reviewing-hits-the-matches-command)).
- Like JPEGs on disk, decoded frames are full resolution, so `--scale` is
  rejected with `--events-dir`.

---

## Reviewing hits: the `matches` command

`scan` gives you numbers in `results.json`. `matches` turns them back into pictures:
it symlinks the single peak frame of every flagged event into one directory,
named so that **a filename sort is a score sort**.

```bash
python zm_motion.py --cache-dir /big/disk/zm-cache matches \
    --results results.json --min-fraction 0.05 --top 200 --clear
```

```
matches/
    040.12pct_eid00001234_f000002.jpg -> /big/disk/zm-cache/1234/2.jpg
    015.00pct_eid00001240_f000007.jpg -> /big/disk/zm-cache/1240/7.jpg
    007.31pct_eid00001301_f000003.jpg -> /big/disk/zm-cache/1301/3.jpg
```

Open the directory in any image browser (geeqie, gthumb, nautilus, even GIMP)
and page through candidates strongest-first. This is usually much faster than
opening events one at a time in the ZoneMinder UI.

- `--min-fraction` / `--top` re-filter the *existing* results file — no rescan
  needed, so you can tighten or loosen the cut in seconds. `--top N` always
  keeps the N highest peaks.
- `--sort time` names files by event start time instead, so a filename sort is
  chronological: `2026-11-08_125209_Founders_eid3353098_f0061_06.10pct.jpg`
  (date, time, monitor name, event, peak frame, peak percentage). Combined
  with `--top`, the N highest peaks are kept and then ordered by time.
- Links point at the local events tree for events with frame JPEGs there,
  otherwise at the cache. For a video-only event the peak frame is decoded
  from its video into the cache (`<frame_id>-video.jpg`); with no cache dir
  it's written as a real JPEG in the output directory under the same name a
  link would have.
- A peak frame that's not available locally is downloaded into the cache (just
  one frame per event, so this is cheap even after a cacheless scan).
  `--no-fetch` skips them instead.
- Events that can't be shown are listed at the end, grouped by reason, with
  what to do about it, e.g.:
  ```
    3 unavailable: event directory not found under /mnt/zm-events, and no --cache-dir to fetch into
        events: 1843825, 1843826, 1843830
        fix: pass --cache-dir (or set cache_dir) so the peak frame can be downloaded over HTTP
  ```
- `--clear` empties the output directory of earlier results first: every
  symlink, plus real files named in either of `matches`' own patterns (the
  video frames it wrote there). Any other file is never touched.
- Needs `--events-dir` or a cache dir, since that's where the frames come from.

---

## Commands reference

| Command            | Purpose                                                          |
|--------------------|-----------------------------------------------------------------|
| `test-connection`  | Verify config + authentication; print ZM version.               |
| `list-events`      | List events by monitor / time window / minimum duration.        |
| `save-frame`       | Save a single frame (defaults to the event's middle frame).     |
| `pick-region`      | Drag a box on a frame to get its `--region` coordinates (GUI).  |
| `annotate-region`  | Draw an ROI box on an image to verify coordinates.              |
| `scan`             | The main command: scan events for motion inside the ROI.        |
| `download`         | Pre-fetch event frames into the cache dir (parallel, resumable). |
| `matches`          | Link (or write) flagged events' peak frames into one directory to browse. |

Run any command with `-h` for its full options, e.g. `python zm_motion.py scan -h`.
The `--config`, `--cache-dir`, `--events-dir`, and `--scale` flags are global and
go *before* the subcommand.

---

## Notes, caveats & troubleshooting

- **Timezone:** ZoneMinder stores `StartTime` in the *server's* local time. Pass
  `--start`/`--end` in that same timezone, or you'll select the wrong events.
- **Camera must be static:** pixel-diffing assumes a fixed camera. A PTZ camera
  that moves, or auto-exposure/IR-cut transitions (day↔night), will register as
  ROI "motion." Pick an ROI and threshold that tolerate this, or restrict the
  time window.
- **Purged recordings can't be analyzed:** if `scan` reports `no usable frames`
  (all frames blank/duplicate/unreadable) or events show 0 frames, the underlying
  JPEGs/MP4s are gone (retention, disk full, or hardware failure). The DB event
  record can survive even when the pixel data does not.
- **Lots of "blank" or "duplicate" skips is normal:** the per-event summary
  counts frames skipped as ZM placeholders (blank) or static/clamped repeats
  (duplicate). A static scene legitimately produces many duplicates — those carry
  no motion, so skipping them costs nothing. If a *real* dark scene is being
  wrongly skipped as blank, lower `--blank-mean` (or set it to `0` to disable).
- **"no access_token returned":** your ZM is older than 1.34 or has API auth
  disabled. This tool only supports token auth.
- **Login returns non-JSON / 404 on `/api/...`:** your `base_url` prefix is
  wrong — try adding or removing a `/zm` segment.
- **Slow scans:** large time windows × many frames = many HTTP fetches. If you
  can mount the events directory, `--events-dir` removes the fetching entirely
  and is by far the biggest win — see
  [Reading frames from a local events tree](#reading-frames-from-a-local-events-tree).
  Otherwise: narrow the window, raise `--sample-every`, pre-filter with
  `list-events`, and use a `--cache-dir` (plus the `download` command) so frames
  are fetched once and reused — see
  [Frame cache & resuming](#frame-cache--resuming). For big fetching jobs,
  `download --workers 8 --scale 50` is the largest lever available.

---

## Provenance

This is a genericized, credential-free rewrite of a one-off investigation script.
Verify behavior against your own ZoneMinder install before relying on results.
