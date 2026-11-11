#!/usr/bin/env python3
"""
zm_motion.py — Find ZoneMinder events with motion in an arbitrary region of the frame.

ZoneMinder's built-in motion detection only scores motion inside *configured zones*.
This tool lets you scan recorded events for image changes inside an arbitrary
rectangular Region Of Interest (ROI) that is NOT set up as a zone — useful for
after-the-fact investigations ("did anything move in *that* corner of the frame
between these two dates?").

It works by reading the JPEG frames of each event — from a local copy of ZM's
events directory if you have one (--events-dir), otherwise from the web API —
cropping each frame to your ROI, and computing a frame-to-frame pixel difference
inside the crop. Events whose ROI difference exceeds a threshold are reported.

No URLs, credentials, or other site-specific values are baked in — everything
comes from a JSON config file (see zm_config.example.json) or CLI flags.

See README.md for full usage, including how to find your ROI coordinates.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable
from urllib.parse import quote

try:
    import requests
except ImportError:
    sys.exit("Missing dependency 'requests'. Run: pip install -r requirements.txt")

try:
    import numpy as np
    from PIL import Image, ImageDraw
except ImportError:
    sys.exit("Missing dependency 'Pillow'/'numpy'. Run: pip install -r requirements.txt")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG_PATH = os.environ.get("ZM_CONFIG", "zm_config.json")


@dataclass
class Config:
    base_url: str
    username: str = ""
    password: str = ""
    verify_ssl: bool = True
    timeout: int = 30
    cache_dir: str | None = None
    events_dir: str | None = None

    @property
    def authenticated(self) -> bool:
        """False for installs with ZM_OPT_USE_AUTH off (no login required)."""
        return bool(self.username)

    @classmethod
    def load(cls, path: str) -> "Config":
        if not os.path.exists(path):
            sys.exit(
                f"Config file not found: {path}\n"
                "Copy zm_config.example.json to zm_config.json and fill it in, "
                "or pass --config / set $ZM_CONFIG."
            )
        with open(path) as fh:
            data = json.load(fh)
        if not data.get("base_url"):
            sys.exit(f"Config {path} is missing required key: base_url")
        if data.get("password") and not data.get("username"):
            sys.exit(f"Config {path} sets a password but no username.")
        return cls(
            base_url=data["base_url"].rstrip("/"),
            # Username/password are optional: a ZoneMinder with authentication
            # disabled serves the API and zms without a token, and sending a
            # login it doesn't want just produces a confusing error.
            username=data.get("username") or "",
            password=data.get("password") or "",
            verify_ssl=data.get("verify_ssl", True),
            timeout=int(data.get("timeout", 30)),
            cache_dir=data.get("cache_dir") or None,
            events_dir=data.get("events_dir") or None,
        )


# --------------------------------------------------------------------------- #
# ZoneMinder API client
# --------------------------------------------------------------------------- #


class ZMClient:
    """Minimal ZoneMinder API client.

    Deliberately uses the bare base_url with no '/zm/' path prefix — many ZM
    installs (and reverse-proxied ones) serve the API at the web root. If your
    install lives under '/zm', just include that in base_url in the config.
    """

    def __init__(
        self,
        cfg: Config,
        cache_dir: str | None = None,
        scale: int = 100,
        events_dir: str | None = None,
    ):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.verify = cfg.verify_ssl
        self._local = threading.local()
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = threading.Lock()
        # Directory for the on-disk frame cache (None disables caching). Frames
        # are stored as <cache_dir>/<event_id>/<frame_id>.jpg.
        self.cache_dir = cache_dir or cfg.cache_dir
        # Percent scale applied by zms when rendering frames (100 = source size).
        self.scale = scale
        # Local copy of ZoneMinder's events tree (e.g. an NFS mount of it). When
        # set, frames are read straight off disk instead of being fetched.
        self.events_dir = events_dir or cfg.events_dir
        self._event_dirs: dict[int, str | None] = {}
        self._event_dirs_lock = threading.Lock()
        self._warned_analyse = False

    def _session(self) -> requests.Session:
        """Return a Session owned by the calling thread.

        requests.Session is not documented as thread-safe — its cookie jar and
        redirect/auth state are mutated per request — so the threaded downloader
        gives each worker its own. The main thread keeps self.session, which is
        what every single-threaded code path uses.
        """
        if threading.current_thread() is threading.main_thread():
            return self.session
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.verify = self.cfg.verify_ssl
            self._local.session = sess
        return sess

    # -- auth ------------------------------------------------------------- #

    def login(self) -> str | None:
        """Authenticate and return an access token (cached until near expiry).

        Returns None when no username is configured — a ZoneMinder with
        authentication disabled serves both the API and zms without a token,
        and POSTing a login to one only produces a confusing failure.

        The token is shared by every thread, so refreshes are serialized: without
        the lock, N workers hitting expiry at once would each POST a login.
        """
        if not self.cfg.authenticated:
            return None

        now = time.time()
        if self._access_token and now < self._token_expires_at - 60:
            return self._access_token

        with self._token_lock:
            # Re-check under the lock — another thread may have just refreshed.
            now = time.time()
            if self._access_token and now < self._token_expires_at - 60:
                return self._access_token

            url = f"{self.cfg.base_url}/api/host/login.json"
            resp = self._session().post(
                url,
                data={"user": self.cfg.username, "pass": self.cfg.password},
                timeout=self.cfg.timeout,
            )
            if resp.status_code != 200:
                sys.exit(
                    f"Login failed ({resp.status_code}) at {url}\n"
                    f"Response: {resp.text[:500]}"
                )
            try:
                payload = resp.json()
            except ValueError:
                sys.exit(f"Login response was not JSON. Check base_url. Body:\n{resp.text[:500]}")

            token = payload.get("access_token")
            if not token:
                # Older ZM (<1.34) used cookie auth; not supported here.
                sys.exit(
                    "Login succeeded but no 'access_token' was returned. "
                    "This tool requires ZoneMinder 1.34+ token auth.\n"
                    f"Payload keys: {list(payload.keys())}"
                )
            self._access_token = token
            # access_token_expires is seconds-from-now (commonly 7200).
            expires_in = float(payload.get("access_token_expires", 3600))
            self._token_expires_at = now + expires_in
            return token

    # -- low-level GET ---------------------------------------------------- #

    def _api_get(self, path: str) -> dict[str, Any]:
        token = self.login()
        url = f"{self.cfg.base_url}{path}"
        if token:
            url += ("&" if "?" in path else "?") + f"token={token}"
        resp = self._session().get(url, timeout=self.cfg.timeout)
        if resp.status_code != 200:
            sys.exit(f"API GET failed ({resp.status_code}): {url}\n{resp.text[:500]}")
        return resp.json()

    # -- events ----------------------------------------------------------- #

    def list_events(
        self,
        monitor_id: int | None,
        start: str | None,
        end: str | None,
        min_duration: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return event records matching the filters.

        Note the URL-encoded space (%20) between field and operator — without it,
        some ZM installs silently ignore the condition.
        """
        conditions: list[str] = []
        if monitor_id is not None:
            conditions.append(f"MonitorId:{monitor_id}")
        if start:
            conditions.append("StartTime %3E=:" + start)  # >=
        if end:
            conditions.append("StartTime %3C=:" + end)  # <=

        # Build path; encode each condition segment but keep '/' separators.
        cond_path = "/".join(quote(c, safe=":%") for c in conditions)
        base = "/api/events/index"
        if cond_path:
            base = f"{base}/{cond_path}"

        events: list[dict[str, Any]] = []
        page = 1
        while True:
            payload = self._api_get(f"{base}.json?page={page}&sort=StartTime&direction=asc")
            chunk = [e["Event"] for e in payload.get("events", [])]
            events.extend(chunk)
            pagination = payload.get("pagination", {})
            page_count = pagination.get("pageCount") or 1
            if page >= page_count:
                break
            page += 1

        if min_duration is not None:
            events = [
                e for e in events
                if e.get("Length") is not None and float(e["Length"]) >= min_duration
            ]
        return events

    def get_event(self, event_id: int) -> dict[str, Any]:
        """Return {'Event': {...}, 'Frame': [...], ...} for one event.

        The API wraps the record in a top-level 'event' key; unwrap it so
        callers can read ['Event'] / ['Frame'] directly.
        """
        payload = self._api_get(f"/api/events/{event_id}.json")
        return payload.get("event", payload)

    # -- local events tree ------------------------------------------------ #

    # How many trailing path components of an event's directory belong to the
    # event, per ZoneMinder's storage scheme. Used to re-root the server-side
    # path the API reports onto a local copy of the events tree:
    #   Deep     <mon>/<yy>/<mm>/<dd>/<hh>/<mm>/<ss>
    #   Medium   <mon>/<YYYY-MM-DD>/<eventid>
    #   Shallow  <mon>/<eventid>
    SCHEME_DEPTH = {"deep": 7, "medium": 3, "shallow": 2}

    def note_event(self, event: dict[str, Any]) -> None:
        """Record where an event lives on disk, from a record we already have.

        Event records from both /api/events/index and /api/events/<id> carry
        FileSystemPath and Scheme, so passing them here means resolving a local
        event directory costs no extra API calls.
        """
        if not self.events_dir:
            return
        try:
            eid = int(event["Id"])
        except (KeyError, TypeError, ValueError):
            return
        with self._event_dirs_lock:
            if eid in self._event_dirs:
                return
        resolved = self._resolve_event_dir(event)
        with self._event_dirs_lock:
            self._event_dirs.setdefault(eid, resolved)

    def _resolve_event_dir(self, event: dict[str, Any]) -> str | None:
        """Map one event record to its directory under self.events_dir."""
        root = self.events_dir
        if not root:
            return None

        candidates: list[str] = []
        scheme = str(event.get("Scheme") or "").strip().lower()

        # Preferred: re-root the absolute server-side path the API reports. This
        # needs no timezone handling and no guessing about the events root.
        fsp = event.get("FileSystemPath")
        if fsp:
            parts = [p for p in str(fsp).replace("\\", "/").split("/") if p]
            depths = [self.SCHEME_DEPTH.get(scheme)] if scheme in self.SCHEME_DEPTH else []
            # Try the other depths too, in case Scheme is absent or disagrees.
            depths += [3, 2, 7]
            for depth in depths:
                if depth and len(parts) >= depth:
                    candidates.append(os.path.join(root, *parts[-depth:]))

        # Fallback: rebuild the path from the individual fields (older ZM APIs
        # don't report FileSystemPath).
        mon = str(event.get("MonitorId") or "").strip()
        eid = str(event.get("Id") or "").strip()
        start = str(event.get("StartTime") or event.get("StartDateTime") or "").strip()
        date, _, clock = start.partition(" ")
        if mon and eid and date:
            candidates.append(os.path.join(root, mon, date, eid))          # Medium
        if mon and date and clock:
            hms = clock.split(":")
            if len(date) >= 10 and len(hms) >= 3:
                candidates.append(                                          # Deep
                    os.path.join(root, mon, date[2:4], date[5:7], date[8:10], *hms[:3])
                )
        if mon and eid:
            candidates.append(os.path.join(root, mon, eid))                 # Shallow

        seen: set[str] = set()
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            if os.path.isdir(path):
                return path
        return None

    def local_event_dir(self, event_id: int) -> str | None:
        """Directory for this event under the local events tree, or None.

        Falls back to one API lookup for events that were never passed through
        note_event() (e.g. `matches`, which starts from a results file).
        """
        if not self.events_dir:
            return None
        with self._event_dirs_lock:
            if event_id in self._event_dirs:
                return self._event_dirs[event_id]
        try:
            record = self.get_event(event_id).get("Event") or {}
        except (requests.RequestException, ValueError, SystemExit):
            record = {}
        resolved = self._resolve_event_dir(record) if record else None
        with self._event_dirs_lock:
            self._event_dirs.setdefault(event_id, resolved)
        return resolved

    def local_frame_path(self, event_id: int, frame_id: int) -> str | None:
        """Path to this frame in the local events tree, or None if not there."""
        directory = self.local_event_dir(event_id)
        if not directory:
            return None

        capture = os.path.join(directory, f"{frame_id:05d}-capture.jpg")
        if os.path.exists(capture):
            return capture

        # Monitors configured to save only analysis JPEGs have no -capture file.
        # Those images have ZM's motion boxes and zone outlines drawn onto them,
        # which is real pixel change inside an ROI — usable, but say so once.
        analyse = os.path.join(directory, f"{frame_id:05d}-analyse.jpg")
        if os.path.exists(analyse):
            if not self._warned_analyse:
                self._warned_analyse = True
                print(
                    f"  NOTE: event {event_id} has no -capture.jpg frames; falling back "
                    "to -analyse.jpg, which has ZoneMinder's motion/zone overlays drawn "
                    "on it and may register as ROI change.",
                    flush=True,
                )
            return analyse
        return None

    # -- frames (images) -------------------------------------------------- #

    def frame_cache_path(self, event_id: int, frame_id: int) -> str | None:
        """Path this frame would occupy in the on-disk cache (None if disabled).

        Scaled frames get a '@<scale>' suffix so that images fetched at
        different --scale values never collide in one cache (a 50%-scale JPEG
        served up to a full-scale scan would silently break ROI coordinates).
        Full-scale frames keep the plain name, so caches predating --scale
        remain valid.
        """
        if not self.cache_dir:
            return None
        name = f"{frame_id}.jpg" if self.scale == 100 else f"{frame_id}@{self.scale}.jpg"
        return os.path.join(self.cache_dir, str(event_id), name)

    def frame_disk_path(self, event_id: int, frame_id: int, fetch: bool = True) -> str | None:
        """Return a readable on-disk path for this frame, or None.

        Prefers the local events tree, then the cache, then (if fetch) downloads
        into the cache. Used by `matches`, which needs a real file to link at.
        """
        local = self.local_frame_path(event_id, frame_id)
        if local:
            return local
        cache_path = self.frame_cache_path(event_id, frame_id)
        if cache_path and os.path.exists(cache_path):
            return cache_path
        if fetch and cache_path:
            self.fetch_frame(event_id, frame_id)
            if os.path.exists(cache_path):
                return cache_path
        return None

    def fetch_frame(self, event_id: int, frame_id: int) -> Image.Image:
        """Return a single JPEG frame.

        Sources, in order: the local events tree (if --events-dir is set), the
        on-disk cache, then /cgi-bin/zms (the portable way to pull one frame out
        of a stored event; the web /index.php?view=image path 404s on some
        installs). When a cache_dir is configured, a previously downloaded frame
        is loaded from disk instead of re-fetched, and freshly downloaded frames
        are written to disk — so an interrupted scan/download resumes without
        re-downloading what it already has.

        A frame read from the local tree is not copied into the cache: it is
        already a file on disk, and duplicating it would waste the space the
        cache exists to manage.
        """
        local_path = self.local_frame_path(event_id, frame_id)
        if local_path:
            try:
                return Image.open(local_path).convert("RGB")
            except Exception as exc:
                # A truncated/unreadable file on the mount shouldn't silently
                # fall through to a download that hides the local problem.
                raise RuntimeError(f"Cannot read {local_path}: {exc}") from exc

        cache_path = self.frame_cache_path(event_id, frame_id)
        if cache_path and os.path.exists(cache_path):
            try:
                return Image.open(cache_path).convert("RGB")
            except Exception:
                # Corrupt/partial cache file — fall through and re-download.
                pass

        token = self.login()
        url = (
            f"{self.cfg.base_url}/cgi-bin/zms"
            f"?mode=single&source=event&event={event_id}&frame={frame_id}"
        )
        if token:
            url += f"&token={token}"
        if self.scale != 100:
            url += f"&scale={self.scale}"
        resp = self._session().get(url, timeout=self.cfg.timeout)
        if resp.status_code != 200 or not resp.content:
            raise RuntimeError(
                f"Failed to fetch frame {frame_id} of event {event_id} "
                f"(HTTP {resp.status_code}, {len(resp.content)} bytes)"
            )
        if not resp.content.startswith(b"\xff\xd8"):
            # zms occasionally answers 200 with an HTML error page rather than a
            # JPEG; caching that would poison every later run for this frame.
            raise RuntimeError(
                f"Frame {frame_id} of event {event_id} was not a JPEG "
                f"({len(resp.content)} bytes)"
            )

        if cache_path:
            # Write atomically so an interrupted write never leaves a partial
            # JPEG that a later run would treat as a valid cached frame.
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            # Thread id in the temp name so two workers racing on the same frame
            # cannot write each other's partial file before the rename.
            tmp = f"{cache_path}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(resp.content)
            os.replace(tmp, cache_path)

        from io import BytesIO
        return Image.open(BytesIO(resp.content)).convert("RGB")


# --------------------------------------------------------------------------- #
# Region / image analysis
# --------------------------------------------------------------------------- #


@dataclass
class Region:
    x: int
    y: int
    w: int
    h: int

    @classmethod
    def parse(cls, spec: str) -> "Region":
        try:
            x, y, w, h = (int(v.strip()) for v in spec.split(","))
        except ValueError:
            sys.exit(f"Invalid --region '{spec}'. Expected 'X,Y,W,H' (pixels), e.g. 100,200,300,150")
        if w <= 0 or h <= 0:
            sys.exit("--region width and height must be positive")
        return cls(x, y, w, h)

    @property
    def box(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.x + self.w, self.y + self.h)

    @property
    def area(self) -> int:
        return self.w * self.h


def roi_diff(a: np.ndarray, b: np.ndarray, pixel_threshold: int) -> dict[str, float]:
    """Compare two equally-sized grayscale ROI arrays.

    Returns metrics describing how much changed:
      changed_pixels   — number of pixels whose abs difference exceeds the threshold
      changed_fraction — changed_pixels / total pixels (0..1)
      mean_diff        — mean absolute difference across the ROI
    """
    if a.shape != b.shape:
        # Resolution changed mid-event (rare); resize b onto a.
        b = np.asarray(
            Image.fromarray(b.astype(np.uint8)).resize((a.shape[1], a.shape[0])),
            dtype=np.float32,
        )
    diff = np.abs(a - b)
    changed = int(np.count_nonzero(diff > pixel_threshold))
    total = a.size or 1
    return {
        "changed_pixels": float(changed),
        "changed_fraction": changed / total,
        "mean_diff": float(diff.mean()),
    }


def is_blank_frame(gray: np.ndarray, blank_mean: float, blank_std: float) -> bool:
    """Detect ZoneMinder's "Failed getting frame" placeholder image.

    When zms cannot extract a frame it returns, with HTTP 200 and a valid JPEG
    body, a near-black image bearing the text "Failed getting frame". If treated
    as real data, the transition real-frame -> black-placeholder registers as
    massive (false) motion. The placeholder is near-uniform and near-black
    (mean ~1, std ~4), which is easily separated from real frames (even dark
    night scenes carry sensor noise / scene texture, giving much higher std).

    A frame is flagged blank only if BOTH its mean brightness and its standard
    deviation fall below the thresholds, so a merely-dark-but-textured real
    frame is not discarded. Set blank_mean <= 0 to disable the check.
    """
    if blank_mean <= 0:
        return False
    return float(gray.mean()) < blank_mean and float(gray.std()) < blank_std


def select_frame_ids(
    total_frames: int,
    frame_records: list[dict[str, Any]],
    frame_type: str,
    sample_every: int,
) -> list[int]:
    """Return the list of FrameIds to examine.

    ZoneMinder only keeps an individual DB record per "interesting" frame
    (alarm frames plus a little context) and collapses the rest into sparse
    "Bulk" records — so the Frame[] metadata is NOT a complete frame list.
    The actual JPEGs, however, are all retrievable by number via zms, so for
    a full ('all') scan we iterate the real 1..total_frames range to get
    complete coverage and proper consecutive-frame diffs.

    For an 'alarm' scan we use the DB records (only alarm frames have them),
    falling back to the full range if none are present.
    """
    if frame_type == "alarm":
        ids = sorted(
            int(f["FrameId"])
            for f in frame_records
            if str(f.get("Type", "")).lower() == "alarm"
        )
        if not ids:  # no alarm records — fall back to a full scan
            ids = list(range(1, total_frames + 1))
    else:
        if total_frames > 0:
            ids = list(range(1, total_frames + 1))
        else:  # no count available — fall back to whatever records exist
            ids = sorted(int(f["FrameId"]) for f in frame_records)

    if sample_every > 1:
        ids = ids[::sample_every]
    return ids


@dataclass
class EventResult:
    event_id: int
    name: str
    start_time: str
    length: float
    max_changed_fraction: float
    max_changed_pixels: float
    peak_frame_id: int | None
    frames_examined: int
    blank_frames: int = 0
    duplicate_frames: int = 0
    fetch_errors: int = 0
    error: str | None = None


def analyze_event(
    client: ZMClient,
    event: dict[str, Any],
    region: Region,
    pixel_threshold: int,
    frame_type: str,
    sample_every: int,
    blank_mean: float = 6.0,
    blank_std: float = 10.0,
    verbose: bool = False,
) -> EventResult:
    eid = int(event["Id"])
    client.note_event(event)

    # Only pay for the per-event detail call when it is actually needed: an
    # 'all' scan with a known frame count uses the 1..N range, so the (sparse)
    # Frame[] records add nothing. Skipping it matters most against a local
    # events tree, where it would otherwise be the only HTTP call per event.
    frame_records: list[dict[str, Any]] = []
    total_frames = int(event.get("Frames") or 0)
    if frame_type == "alarm" or total_frames <= 0:
        detail = client.get_event(eid)
        frame_records = detail.get("Frame") or []
        if total_frames <= 0:
            total_frames = int(detail.get("Event", {}).get("Frames") or 0)

    chosen = select_frame_ids(total_frames, frame_records, frame_type, sample_every)

    res = EventResult(
        event_id=eid,
        name=event.get("Name", ""),
        start_time=event.get("StartTime", ""),
        length=float(event.get("Length") or 0.0),
        max_changed_fraction=0.0,
        max_changed_pixels=0.0,
        peak_frame_id=None,
        frames_examined=0,
    )

    if not chosen:
        res.error = "no frames"
        return res

    prev: np.ndarray | None = None
    prev_hash: int | None = None
    for fid in chosen:
        try:
            img = client.fetch_frame(eid, fid)
        except RuntimeError:
            # A single unreadable frame shouldn't abort the whole event; skip
            # it. The diff resumes from the next successfully fetched frame.
            res.fetch_errors += 1
            prev = None
            continue

        gray_full = np.asarray(img.convert("L"), dtype=np.float32)

        # Skip ZoneMinder's "Failed getting frame" black placeholder, which zms
        # serves (HTTP 200, valid JPEG) when it cannot extract a real frame.
        if is_blank_frame(gray_full, blank_mean, blank_std):
            res.blank_frames += 1
            prev = None
            continue

        # Skip clamp/duplicate frames. zms clamps an out-of-range frame number
        # to an existing frame, so consecutive byte-identical frames are not
        # real motion data — drop them (they only ever yield zero diff anyway).
        cur_hash = hash(gray_full.tobytes())
        if prev_hash is not None and cur_hash == prev_hash:
            res.duplicate_frames += 1
            continue
        prev_hash = cur_hash

        cur = gray_full[region.y:region.y + region.h, region.x:region.x + region.w]
        if prev is not None:
            m = roi_diff(prev, cur, pixel_threshold)
            res.frames_examined += 1
            if m["changed_fraction"] > res.max_changed_fraction:
                res.max_changed_fraction = m["changed_fraction"]
                res.max_changed_pixels = m["changed_pixels"]
                res.peak_frame_id = fid
            if verbose:
                print(
                    f"    event {eid} frame {fid}: "
                    f"changed={m['changed_fraction']*100:.2f}% "
                    f"({int(m['changed_pixels'])}px) mean={m['mean_diff']:.1f}"
                )
        prev = cur

    if res.frames_examined == 0:
        res.error = (
            f"no usable frames (blank={res.blank_frames}, "
            f"dup={res.duplicate_frames}, fetch_errors={res.fetch_errors})"
        )
    elif verbose and (res.blank_frames or res.duplicate_frames or res.fetch_errors):
        print(
            f"    event {eid}: skipped {res.blank_frames} blank, "
            f"{res.duplicate_frames} duplicate, {res.fetch_errors} unreadable; "
            f"analyzed {res.frames_examined} pair(s)"
        )
    return res


# --------------------------------------------------------------------------- #
# Subcommands
# --------------------------------------------------------------------------- #


def make_client(args: argparse.Namespace) -> ZMClient:
    """Build a ZMClient, letting CLI flags override the config values."""
    cfg = Config.load(args.config)
    scale = int(getattr(args, "scale", 100) or 100)
    if not 1 <= scale <= 400:
        sys.exit("--scale must be between 1 and 400 (percent); anything over 100 upscales.")

    events_dir = getattr(args, "events_dir", None) or cfg.events_dir
    if events_dir:
        if not os.path.isdir(events_dir):
            sys.exit(f"--events-dir is not a directory: {events_dir}")
        if scale != 100:
            # Frames on disk are stored at source resolution, so a scaled run
            # would mix full-size local frames with downscaled fetched ones and
            # silently invalidate the ROI coordinates for one of them.
            sys.exit(
                "--scale cannot be combined with --events-dir: frames on disk are "
                "always full resolution, so ROI coordinates would mean different "
                "things for local and fetched frames."
            )
    return ZMClient(
        cfg,
        cache_dir=getattr(args, "cache_dir", None),
        scale=scale,
        events_dir=events_dir,
    )


def cmd_test_connection(args: argparse.Namespace) -> int:
    client = make_client(args)
    token = client.login()
    if token:
        print(f"OK — authenticated to {client.cfg.base_url}")
        print(f"Access token (truncated): {token[:24]}...")
    else:
        print(f"OK — reaching {client.cfg.base_url} without authentication")
        print("(no username configured; assuming ZM_OPT_USE_AUTH is off)")
    # Sanity check an API read.
    version = client._api_get("/api/host/getVersion.json")
    print(f"ZoneMinder version: {version.get('version', '?')}, API: {version.get('apiversion', '?')}")

    if client.events_dir:
        print(f"\nLocal events tree: {client.events_dir}")
        # Prove the mount actually resolves, rather than just existing: locate a
        # real event and confirm its frames are readable. Ask for one page of
        # newest-first events — list_events() would page through the entire
        # table (tens of thousands of rows) for an unfiltered query.
        payload = client._api_get(
            "/api/events/index.json?page=1&sort=StartTime&direction=desc"
        )
        events = [e["Event"] for e in payload.get("events", [])][:1]
        if not events:
            print("  (no events returned by the API, so nothing to verify against)")
            return 0
        ev = events[0]
        eid = int(ev["Id"])
        client.note_event(ev)
        directory = client.local_event_dir(eid)
        if not directory:
            print(
                f"  WARNING: could not locate event {eid} under it.\n"
                f"  ZoneMinder reports it at {ev.get('FileSystemPath')!r} "
                f"(Scheme={ev.get('Scheme')!r}); --events-dir should point at the "
                "directory holding the per-monitor subdirectories."
            )
            return 1
        print(f"  event {eid} -> {directory}")
        frame = client.local_frame_path(eid, 1)
        print(f"  frame 1 -> {frame if frame else 'NOT FOUND (event may be video-only)'}")
    return 0


def cmd_list_events(args: argparse.Namespace) -> int:
    client = make_client(args)
    events = client.list_events(args.monitor, args.start, args.end, args.min_duration)
    if not events:
        print("No events matched.")
        return 0
    print(f"{'EventId':>8}  {'StartTime':<20} {'Len(s)':>7}  {'Frames':>6}  Name")
    print("-" * 70)
    for e in events:
        print(
            f"{e['Id']:>8}  {e.get('StartTime',''):<20} "
            f"{float(e.get('Length') or 0):>7.1f}  "
            f"{e.get('Frames') or '?':>6}  {e.get('Name','')}"
        )
    print(f"\n{len(events)} event(s).")
    return 0


def cmd_save_frame(args: argparse.Namespace) -> int:
    client = make_client(args)
    frame_id = args.frame
    if frame_id is None:
        # Default to a middle frame so the user gets a representative image.
        detail = client.get_event(args.event)
        frames = detail.get("Frame") or []
        if not frames:
            sys.exit(f"Event {args.event} has no frame metadata.")
        frame_id = int(frames[len(frames) // 2]["FrameId"])
        print(f"No --frame given; using middle frame {frame_id}.")
    img = client.fetch_frame(args.event, frame_id)
    img.save(args.output)
    print(f"Saved frame {frame_id} of event {args.event} -> {args.output} ({img.width}x{img.height})")
    return 0


def cmd_annotate_region(args: argparse.Namespace) -> int:
    region = Region.parse(args.region)
    img = Image.open(args.image).convert("RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle(region.box, outline=(255, 0, 0), width=3)
    label = f"{region.x},{region.y} {region.w}x{region.h}"
    draw.text((region.x + 4, max(0, region.y - 14)), label, fill=(255, 0, 0))
    img.save(args.output)
    print(f"Wrote {args.output} with ROI {label} drawn on {os.path.basename(args.image)}")
    if region.x + region.w > img.width or region.y + region.h > img.height:
        print(
            f"  WARNING: ROI extends beyond image bounds ({img.width}x{img.height}). "
            "It will be clipped during analysis."
        )
    return 0


def _tk_photo_image(tk_module: Any, image: Image.Image, master: Any) -> Any:
    """Build a Tk-displayable image, preferring PIL's ImageTk.

    Falls back to handing Tk a base64 PNG, which Tk 8.6 decodes natively — some
    distributions package PIL's Tk bindings separately from Pillow itself.

    The master is passed explicitly: a PhotoImage otherwise attaches to Tk's
    default root, which is the wrong interpreter if one was already created.
    """
    try:
        from PIL import ImageTk

        return ImageTk.PhotoImage(image, master=master)
    except ImportError:
        import base64
        from io import BytesIO

        buf = BytesIO()
        image.save(buf, format="PNG")
        return tk_module.PhotoImage(data=base64.b64encode(buf.getvalue()), master=master)


def cmd_pick_region(args: argparse.Namespace) -> int:
    """Drag a rectangle on a frame and get the --region string back.

    annotate-region verifies coordinates you already have; this is how you get
    them in the first place without reading pixel positions out of an image
    editor. Uses Tkinter, which ships with Python, rather than pulling in OpenCV
    (~70 MB) for one rectangle selector.
    """
    try:
        import tkinter as tk
    except ImportError:
        sys.exit(
            "pick-region needs Tkinter, which is missing from this Python build.\n"
            "Install it (Debian/Ubuntu: apt install python3-tk; Fedora: python3-tkinter),\n"
            "or read the coordinates off the image in an editor and check them with\n"
            "annotate-region."
        )

    img = Image.open(args.image).convert("RGB")

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        sys.exit(
            f"Cannot open a window ({exc}).\n"
            "pick-region needs a display. Over SSH, use 'ssh -X', or copy the frame to "
            "a desktop machine, or fall back to annotate-region with hand-read coordinates."
        )

    root.title(f"pick-region — {os.path.basename(args.image)} ({img.width}x{img.height})")

    # Shrink to fit the screen; all reported coordinates are mapped back to full
    # resolution, so the ROI is in source pixels no matter how it's displayed.
    max_w = max(320, int(root.winfo_screenwidth() * 0.9))
    max_h = max(240, int(root.winfo_screenheight() * 0.82))
    scale = min(1.0, max_w / img.width, max_h / img.height)
    disp_w = max(1, round(img.width * scale))
    disp_h = max(1, round(img.height * scale))
    disp_img = img if scale == 1.0 else img.resize((disp_w, disp_h), Image.LANCZOS)
    photo = _tk_photo_image(tk, disp_img, root)

    canvas = tk.Canvas(root, width=disp_w, height=disp_h, cursor="crosshair", highlightthickness=0)
    canvas.pack()
    canvas.create_image(0, 0, anchor="nw", image=photo)
    canvas.image = photo  # keep a reference; Tk does not own it

    zoom_note = "" if scale == 1.0 else f"  (shown at {scale * 100:.0f}%)"
    status = tk.Label(
        root,
        text=f"Drag a rectangle.  ENTER = accept,  R = reset,  ESC = cancel{zoom_note}",
        anchor="w",
        font=("TkDefaultFont", 11),
    )
    status.pack(fill="x", padx=6, pady=4)

    state: dict[str, Any] = {"anchor": None, "rect": None, "region": None, "result": None}
    if args.region:
        state["region"] = Region.parse(args.region)

    def to_source(x: float, y: float) -> tuple[int, int]:
        """Canvas point -> source-image pixel, clamped to the frame."""
        sx = min(max(x / scale, 0), img.width)
        sy = min(max(y / scale, 0), img.height)
        return int(round(sx)), int(round(sy))

    def draw(region: Region | None) -> None:
        if state["rect"] is not None:
            canvas.delete(state["rect"])
            state["rect"] = None
        if region is None:
            return
        state["rect"] = canvas.create_rectangle(
            region.x * scale, region.y * scale,
            (region.x + region.w) * scale, (region.y + region.h) * scale,
            outline="#ff2d2d", width=2,
        )

    def show(region: Region | None, verb: str = "") -> None:
        if region is None:
            status.config(text=f"Drag a rectangle.  ENTER = accept,  R = reset,  ESC = cancel{zoom_note}")
            return
        status.config(
            text=f"{verb}--region {region.x},{region.y},{region.w},{region.h}"
                 f"   ({region.w}x{region.h} px, {region.area:,} px²)"
        )

    def on_press(event: Any) -> None:
        state["anchor"] = to_source(event.x, event.y)

    def on_drag(event: Any) -> None:
        if state["anchor"] is None:
            return
        x0, y0 = state["anchor"]
        x1, y1 = to_source(event.x, event.y)
        # Normalize so dragging in any direction yields a positive-size box.
        region = Region(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        if region.w < 1 or region.h < 1:
            return
        state["region"] = region
        draw(region)
        show(region)

    def on_release(event: Any) -> None:
        on_drag(event)
        state["anchor"] = None

    def accept(_event: Any = None) -> None:
        if state["region"] is None:
            status.config(text="Drag a rectangle first (or press ESC to cancel).")
            return
        state["result"] = state["region"]
        root.destroy()

    def reset(_event: Any = None) -> None:
        state["region"] = None
        draw(None)
        show(None)

    def cancel(_event: Any = None) -> None:
        state["result"] = None
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    root.bind("<Return>", accept)
    root.bind("<KP_Enter>", accept)
    root.bind("<Escape>", cancel)
    root.bind("r", reset)
    root.bind("R", reset)
    root.protocol("WM_DELETE_WINDOW", cancel)

    buttons = tk.Frame(root)
    buttons.pack(fill="x", padx=6, pady=(0, 6))
    tk.Button(buttons, text="Accept (Enter)", command=accept).pack(side="left")
    tk.Button(buttons, text="Reset (R)", command=reset).pack(side="left", padx=6)
    tk.Button(buttons, text="Cancel (Esc)", command=cancel).pack(side="left")

    if state["region"] is not None:
        draw(state["region"])
        show(state["region"], "starting from ")

    print("Opening picker — drag a rectangle, then press ENTER (ESC cancels).", flush=True)
    root.update()
    root.lift()
    root.attributes("-topmost", True)
    root.after(200, lambda: root.attributes("-topmost", False))
    # Take keyboard focus explicitly: some window managers don't focus a newly
    # mapped window, and then ENTER/ESC would appear to do nothing.
    canvas.focus_set()
    try:
        root.focus_force()
    except tk.TclError:
        pass
    root.mainloop()

    region = state["result"]
    if region is None:
        print("Cancelled; no region selected.")
        return 1

    spec = f"{region.x},{region.y},{region.w},{region.h}"
    print(f"\nRegion: {region.w}x{region.h} px at ({region.x}, {region.y})")
    print(f"\n  --region {spec}\n")

    if args.output:
        preview = img.copy()
        drawer = ImageDraw.Draw(preview)
        drawer.rectangle(region.box, outline=(255, 0, 0), width=3)
        drawer.text((region.x + 4, max(0, region.y - 14)), spec, fill=(255, 0, 0))
        preview.save(args.output)
        print(f"Preview written to {args.output}")
    return 0


RESULTS_FORMAT = 2


def scan_params(args: argparse.Namespace, client: ZMClient, region: Region) -> dict[str, Any]:
    """The settings that determine an event's scan result.

    Stored in the results file so --resume can refuse to mix results computed
    with different settings. Event selection and --min-fraction are left out:
    widening the time window or re-filtering doesn't invalidate past results.
    """
    return {
        "region": [region.x, region.y, region.w, region.h],
        "pixel_threshold": args.pixel_threshold,
        "frame_type": args.frame_type,
        "sample_every": args.sample_every,
        "blank_mean": args.blank_mean,
        "blank_std": args.blank_std,
        "scale": client.scale,
    }


def load_results_file(path: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Read a scan results file: (params, results).

    Accepts the current {"format", "params", "results"} object and the older
    bare JSON array (which carries no params, so it can't be resumed).
    """
    with open(path) as fh:
        data = json.load(fh)
    if isinstance(data, list):
        return None, data
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        return data.get("params"), data["results"]
    sys.exit(f"{path} is not a scan results file.")


def write_results_file(path: str, params: dict[str, Any], results: list[dict[str, Any]]) -> None:
    """Atomically (re)write the results file, so a kill never leaves it half-written."""
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump({"format": RESULTS_FORMAT, "params": params, "results": results}, fh, indent=2)
    os.replace(tmp, path)


def cmd_scan(args: argparse.Namespace) -> int:
    client = make_client(args)
    region = Region.parse(args.region)
    params = scan_params(args, client, region)

    # Settle the output file before any slow work, so a bad flag combination
    # fails in seconds rather than after a long scan.
    done: dict[int, dict[str, Any]] = {}
    if os.path.exists(args.json_out):
        if args.resume:
            old_params, old_results = load_results_file(args.json_out)
            if old_params is None:
                sys.exit(
                    f"{args.json_out} is from an older version and records no scan "
                    "settings, so it can't be resumed safely. Use --force to overwrite "
                    "it or --json-out to pick another file."
                )
            if old_params != params:
                diffs = ", ".join(
                    f"{k}: file={old_params.get(k)!r} now={params.get(k)!r}"
                    for k in sorted(set(old_params) | set(params))
                    if old_params.get(k) != params.get(k)
                )
                sys.exit(
                    f"Can't resume {args.json_out}: it was scanned with different "
                    f"settings ({diffs})."
                )
            # Keep successful results; events that errored get another try.
            done = {int(r["event_id"]): r for r in old_results if not r.get("error")}
        elif not args.force:
            sys.exit(
                f"{args.json_out} already exists. Use --resume to continue that scan, "
                "--force to overwrite it, or --json-out to write somewhere else."
            )
    elif args.resume:
        print(f"Note: {args.json_out} doesn't exist yet; starting a fresh scan.")

    if args.event:
        events = [client.get_event(args.event)["Event"]]
    else:
        events = client.list_events(args.monitor, args.start, args.end, args.min_duration)

    if not events:
        print("No events matched.")
        return 0

    cache_note = f", cache={client.cache_dir}" if client.cache_dir else ""
    local_note = f", events_dir={client.events_dir}" if client.events_dir else ""
    print(
        f"Scanning {len(events)} event(s) for motion in ROI "
        f"{region.x},{region.y} {region.w}x{region.h} "
        f"(pixel_threshold={args.pixel_threshold}, frames={args.frame_type}, "
        f"sample_every={args.sample_every}{cache_note}{local_note})\n"
    )
    if client.events_dir:
        for ev in events:
            client.note_event(ev)
        found = sum(1 for ev in events if client.local_event_dir(int(ev["Id"])))
        print(
            f"  {found}/{len(events)} event(s) located in {client.events_dir}"
            + ("" if found == len(events) else "; the rest will be fetched over HTTP")
            + "\n"
        )

    # Results from a resumed file stay in it even if this run's event selection
    # doesn't cover them; only events still to do are scanned.
    results: dict[int, dict[str, Any]] = dict(done)
    todo = [ev for ev in events if int(ev["Id"]) not in done]
    if done:
        print(
            f"Resuming {args.json_out}: {len(events) - len(todo)}/{len(events)} event(s) "
            f"already scanned, {len(todo)} to go.\n"
        )
    # Write the file up front so it exists (and --resume works) from the start.
    write_results_file(args.json_out, params, list(results.values()))

    try:
        for i, ev in enumerate(todo, 1):
            scan_one(args, client, region, ev, i, len(todo), results, params)
    except KeyboardInterrupt:
        print(
            f"\nInterrupted. {len(results)} result(s) saved in {args.json_out}; "
            "re-run with --resume (in place of --force, if used) to continue."
        )
        return 130

    rows = [EventResult(**r) for r in results.values()]
    hits = [r for r in rows if not r.error and r.max_changed_fraction >= args.min_fraction]
    hits.sort(key=lambda r: r.max_changed_fraction, reverse=True)

    print("\n" + "=" * 72)
    print(f"RESULTS: {len(hits)} event(s) in {args.json_out} with ROI motion >= {args.min_fraction*100:.2f}%")
    print("=" * 72)
    print(f"{'EventId':>8}  {'StartTime':<20} {'Peak%':>7} {'PeakFrame':>9}  Name")
    for r in hits:
        print(
            f"{r.event_id:>8}  {r.start_time:<20} "
            f"{r.max_changed_fraction*100:>6.2f}% {str(r.peak_frame_id):>9}  {r.name}"
        )
    print(f"\nFull results ({len(results)} event(s)) are in {args.json_out}")
    return 0


def scan_one(
    args: argparse.Namespace,
    client: ZMClient,
    region: Region,
    ev: dict[str, Any],
    i: int,
    total: int,
    results: dict[int, dict[str, Any]],
    params: dict[str, Any],
) -> None:
    """Scan one event, print its line, and save it to the results file."""
    print(f"[{i}/{total}] event {ev['Id']} ({ev.get('StartTime','')}) ...", flush=True)
    r = analyze_event(
        client, ev, region,
        pixel_threshold=args.pixel_threshold,
        frame_type=args.frame_type,
        sample_every=args.sample_every,
        blank_mean=args.blank_mean,
        blank_std=args.blank_std,
        verbose=args.verbose,
    )
    if r.error:
        print(f"      -> ERROR: {r.error}")
    else:
        flag = "  <<< MOTION" if r.max_changed_fraction >= args.min_fraction else ""
        print(
            f"      -> peak {r.max_changed_fraction*100:.2f}% "
            f"({int(r.max_changed_pixels)}px) at frame {r.peak_frame_id} "
            f"over {r.frames_examined} frame-pairs{flag}"
        )
    results[r.event_id] = r.__dict__
    write_results_file(args.json_out, params, list(results.values()))


def cmd_download(args: argparse.Namespace) -> int:
    """Pre-fetch frames into the on-disk cache so a later scan reads from disk.

    Downloading frames is by far the slowest part of a scan, so this lets you
    fill the cache up front (and resume if interrupted — already-cached frames
    are skipped). Use the SAME --frame-type/--sample-every here as you will for
    the scan, or the default full coverage, so the scan actually hits the cache.
    """
    client = make_client(args)
    if not client.cache_dir:
        sys.exit("download requires a cache directory: pass --cache-dir or set cache_dir in the config.")

    if args.event:
        events = [client.get_event(args.event)["Event"]]
    else:
        events = client.list_events(args.monitor, args.start, args.end, args.min_duration)
    if not events:
        print("No events matched.")
        return 0

    if client.events_dir:
        for ev in events:
            client.note_event(ev)
        print(
            f"Reading from {client.events_dir}; only frames missing from the local "
            "events tree will be downloaded.\n"
        )

    workers = max(1, args.workers)

    # Plan the work so we can show meaningful progress.
    plan: list[tuple[int, list[int]]] = []
    if args.frame_type == "alarm":
        # 'alarm' needs one extra API round trip per event to read the frame
        # records; fetch those concurrently too, since it is pure latency.
        def _alarm_ids(ev: dict[str, Any]) -> tuple[int, list[int]]:
            eid = int(ev["Id"])
            total = int(ev.get("Frames") or 0)
            recs = client.get_event(eid).get("Frame") or []
            return eid, select_frame_ids(total, recs, "alarm", args.sample_every)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            plan = list(ex.map(_alarm_ids, events))
    else:
        for ev in events:
            eid = int(ev["Id"])
            total = int(ev.get("Frames") or 0)
            plan.append((eid, select_frame_ids(total, [], "all", args.sample_every)))

    # Drop events with no frames to fetch; the per-event progress below walks
    # `plan` in step with the task stream and an empty entry would desync it.
    empty = [eid for eid, ids in plan if not ids]
    plan = [(eid, ids) for eid, ids in plan if ids]
    if empty:
        print(f"Skipping {len(empty)} event(s) with no frames: {empty[:10]}"
              f"{' ...' if len(empty) > 10 else ''}")

    tasks: list[tuple[int, int]] = [(eid, fid) for eid, ids in plan for fid in ids]
    total_planned = len(tasks)
    scale_note = f", scale={client.scale}%" if client.scale != 100 else ""
    print(
        f"Downloading frames for {len(events)} event(s) into {client.cache_dir}\n"
        f"  frame_type={args.frame_type}, sample_every={args.sample_every}, "
        f"workers={workers}{scale_note}, ~{total_planned} frames planned\n"
    )
    if not tasks:
        print("Nothing to download.")
        return 0

    def download_one(task: tuple[int, int]) -> str:
        eid, fid = task
        if client.local_frame_path(eid, fid):
            return "local"          # already on disk in the events tree
        path = client.frame_cache_path(eid, fid)
        if path and os.path.exists(path):
            return "cached"
        try:
            client.fetch_frame(eid, fid)  # downloads and writes to cache
            return "downloaded"
        except RuntimeError:
            return "error"
        except requests.RequestException:
            # Connection reset / timeout against a busy zms — one frame's
            # failure shouldn't tear down the whole run.
            return "error"

    downloaded = cached = errors = local = 0
    done = 0
    ev_index = 0
    ev_dl = ev_cached = ev_err = ev_local = 0
    ev_seen = 0

    # ThreadPoolExecutor.map yields results in submission order, so tasks stay
    # grouped by event and the per-event summaries below remain accurate and
    # in order regardless of how many workers ran them.
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for (eid, _fid), status in zip(tasks, ex.map(download_one, tasks)):
            done += 1
            ev_seen += 1
            if status == "downloaded":
                downloaded += 1
                ev_dl += 1
            elif status == "cached":
                cached += 1
                ev_cached += 1
            elif status == "local":
                local += 1
                ev_local += 1
            else:
                errors += 1
                ev_err += 1

            if ev_seen == len(plan[ev_index][1]):
                local_part = f", local {ev_local}" if local else ""
                print(
                    f"[{ev_index + 1}/{len(plan)}] event {eid}: "
                    f"downloaded {ev_dl}, already-cached {ev_cached}{local_part}, "
                    f"errors {ev_err} ({ev_seen} frames)",
                    flush=True,
                )
                ev_index += 1
                ev_dl = ev_cached = ev_err = ev_local = ev_seen = 0

            if done % 200 == 0:
                local_part = f", local={local}" if local else ""
                print(
                    f"  ... {done}/{total_planned} frames "
                    f"(downloaded={downloaded}, cached={cached}{local_part}, errors={errors})",
                    flush=True,
                )

    local_part = f", already-local={local}" if local else ""
    print(
        f"\nDone. downloaded={downloaded}, already-cached={cached}{local_part}, "
        f"errors={errors} of {total_planned} planned frames.\nCache: {client.cache_dir}"
    )
    return 0


def cmd_matches(args: argparse.Namespace) -> int:
    """Symlink each flagged event's peak frame into one directory for review.

    `scan` gives you numbers (results.json); this turns them back into pictures. The
    link names lead with the zero-padded peak percentage, so any image browser
    (geeqie, gthumb, nautilus) sorting by filename shows you the strongest
    candidates first — far faster than opening events one at a time in the ZM UI.
    """
    client = make_client(args)
    if not client.cache_dir and not client.events_dir:
        sys.exit(
            "matches needs frames on disk to link at: pass --events-dir (a local copy "
            "of ZoneMinder's events tree) or --cache-dir, or set events_dir/cache_dir "
            "in the config. With only a cache dir, peak frames missing from it are "
            "fetched into it (one frame per event) unless --no-fetch is given."
        )

    if not os.path.exists(args.results):
        sys.exit(f"Results file not found: {args.results} (create it with 'scan')")
    _, results = load_results_file(args.results)

    rows = [
        r for r in results
        if not r.get("error")
        and r.get("peak_frame_id") is not None
        and float(r.get("max_changed_fraction") or 0.0) >= args.min_fraction
    ]
    rows.sort(key=lambda r: float(r["max_changed_fraction"]), reverse=True)
    if args.top is not None:
        rows = rows[: args.top]

    if not rows:
        print(
            f"No events in {args.results} reached {args.min_fraction * 100:.2f}%. "
            "Lower --min-fraction to widen the net."
        )
        return 0

    os.makedirs(args.out, exist_ok=True)
    if args.clear:
        # Only ever unlink symlinks — never a real file that happens to live here.
        removed = 0
        for name in os.listdir(args.out):
            path = os.path.join(args.out, name)
            if os.path.islink(path):
                os.unlink(path)
                removed += 1
        if removed:
            print(f"Cleared {removed} existing symlink(s) from {args.out}/")

    linked = fetched = missing = 0
    for r in rows:
        eid = int(r["event_id"])
        fid = int(r["peak_frame_id"])
        pct = float(r["max_changed_fraction"]) * 100.0

        # Prefer a frame already on disk (local events tree, then cache); only
        # download when neither has it and we're allowed to.
        path = client.frame_disk_path(eid, fid, fetch=False)
        if path is None:
            if args.no_fetch or not client.cache_dir:
                missing += 1
                continue
            try:
                path = client.frame_disk_path(eid, fid, fetch=True)
                if path is None:
                    missing += 1
                    continue
                fetched += 1
            except (RuntimeError, requests.RequestException) as exc:
                print(f"  event {eid} frame {fid}: {exc}")
                missing += 1
                continue

        # Pad the percentage so a lexical filename sort matches score order.
        link = os.path.join(args.out, f"{pct:06.2f}pct_eid{eid:08d}_f{fid:06d}.jpg")
        if os.path.islink(link) or os.path.exists(link):
            os.unlink(link)
        os.symlink(os.path.abspath(path), link)
        linked += 1

    print(
        f"\nLinked {linked} frame(s) into {args.out}/ "
        f"(fetched {fetched} not already cached, {missing} unavailable)."
    )
    print(f"Browse them sorted by name — highest ROI change first: {os.path.abspath(args.out)}")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

ZM_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def zm_time(value: str) -> str:
    """argparse type for --start/--end: require 'YYYY-MM-DD HH:MM:SS'.

    The value is passed straight into ZM's API filter, which silently matches
    nothing for a malformed timestamp, so reject it up front instead.
    """
    try:
        datetime.strptime(value, ZM_TIME_FORMAT)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid time {value!r}: expected 'YYYY-MM-DD HH:MM:SS' "
            "(ZM server local time), e.g. '2026-04-29 00:00:00'"
        ) from None
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="zm_motion.py",
        description="Find ZoneMinder events with motion in an arbitrary (non-zone) region of the frame.",
    )
    p.add_argument(
        "--config", default=DEFAULT_CONFIG_PATH,
        help=f"Path to JSON config (default: {DEFAULT_CONFIG_PATH} or $ZM_CONFIG)",
    )
    p.add_argument(
        "--cache-dir", default=None,
        help="Directory for the on-disk frame cache (overrides 'cache_dir' in the "
             "config). Frames are stored as <cache-dir>/<event_id>/<frame_id>.jpg and "
             "reused on later runs, so scans/downloads resume without re-downloading.",
    )
    p.add_argument(
        "--events-dir", default=None, metavar="PATH",
        help="Local copy of ZoneMinder's events tree (e.g. an NFS mount of "
             "/var/cache/zoneminder/events), overriding 'events_dir' in the config. "
             "When set, frames are read straight off disk instead of being fetched "
             "over HTTP — far faster, and it needs no frame cache. Point it at the "
             "directory containing the per-monitor subdirectories. Events not found "
             "locally still fall back to downloading.",
    )
    p.add_argument(
        "--scale", type=int, default=100, metavar="PCT",
        help="Percent scale zms renders frames at (default 100 = source resolution). "
             "50 quarters the bytes and speeds downloads up substantially, but ROI "
             "coordinates are in SCALED pixels — use the same --scale for save-frame, "
             "download, and scan. Scaled frames are cached separately from full-size ones.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # test-connection
    sp = sub.add_parser("test-connection", help="Verify config + authentication.")
    sp.set_defaults(func=cmd_test_connection)

    # list-events
    sp = sub.add_parser("list-events", help="List events matching monitor / time filters.")
    sp.add_argument("--monitor", type=int, help="Monitor ID (e.g. 6)")
    sp.add_argument(
        "--start", type=zm_time,
        help="StartTime >= (ZM server local time, 'YYYY-MM-DD HH:MM:SS')",
    )
    sp.add_argument(
        "--end", type=zm_time,
        help="StartTime <= (ZM server local time, 'YYYY-MM-DD HH:MM:SS')",
    )
    sp.add_argument("--min-duration", type=float, help="Only events at least N seconds long")
    sp.set_defaults(func=cmd_list_events)

    # save-frame
    sp = sub.add_parser("save-frame", help="Download one frame (to pick ROI coordinates from).")
    sp.add_argument("--event", type=int, required=True, help="Event ID")
    sp.add_argument("--frame", type=int, help="FrameId (default: middle frame of the event)")
    sp.add_argument("-o", "--output", default="frame.jpg", help="Output image path (default frame.jpg)")
    sp.set_defaults(func=cmd_save_frame)

    # pick-region
    sp = sub.add_parser(
        "pick-region",
        help="Drag a rectangle on a frame to get its --region coordinates (needs a display).",
    )
    sp.add_argument("--image", required=True, help="Image to pick on (e.g. one saved by save-frame)")
    sp.add_argument(
        "--region",
        help="Start from an existing 'X,Y,W,H' box instead of a blank frame, to refine it",
    )
    sp.add_argument("-o", "--output", help="Also write an annotated preview to this path")
    sp.set_defaults(func=cmd_pick_region)

    # annotate-region
    sp = sub.add_parser("annotate-region", help="Draw an ROI box on an image to verify coordinates.")
    sp.add_argument("--image", required=True, help="Input image (e.g. one saved by save-frame)")
    sp.add_argument("--region", required=True, help="ROI as 'X,Y,W,H' in pixels")
    sp.add_argument("-o", "--output", default="region.jpg", help="Annotated output (default region.jpg)")
    sp.set_defaults(func=cmd_annotate_region)

    # scan
    sp = sub.add_parser("scan", help="Scan events for motion inside the ROI (the main command).")
    sp.add_argument("--region", required=True, help="ROI as 'X,Y,W,H' in pixels")
    grp = sp.add_argument_group("event selection")
    grp.add_argument("--event", type=int, help="Scan a single event ID (overrides the filters below)")
    grp.add_argument("--monitor", type=int, help="Monitor ID")
    grp.add_argument(
        "--start", type=zm_time,
        help="StartTime >= (ZM server local time, 'YYYY-MM-DD HH:MM:SS')",
    )
    grp.add_argument(
        "--end", type=zm_time,
        help="StartTime <= (ZM server local time, 'YYYY-MM-DD HH:MM:SS')",
    )
    grp.add_argument("--min-duration", type=float, help="Only events at least N seconds long")
    tune = sp.add_argument_group("detection tuning")
    tune.add_argument(
        "--pixel-threshold", type=int, default=25,
        help="Per-pixel grayscale delta (0-255) that counts as 'changed' (default 25)",
    )
    tune.add_argument(
        "--min-fraction", type=float, default=0.02,
        help="Fraction of ROI pixels (0-1) that must change to flag an event (default 0.02 = 2%%)",
    )
    tune.add_argument(
        "--frame-type", choices=["all", "alarm"], default="all",
        help="Examine all frames or only ZM 'alarm' frames (default all)",
    )
    tune.add_argument(
        "--sample-every", type=int, default=1,
        help="Only examine every Nth selected frame (speeds up long events; default 1)",
    )
    tune.add_argument(
        "--blank-mean", type=float, default=6.0,
        help="Treat a frame as ZM's black 'Failed getting frame' placeholder if its "
             "mean brightness is below this AND std is below --blank-std (default 6.0; "
             "set 0 to disable placeholder skipping)",
    )
    tune.add_argument(
        "--blank-std", type=float, default=10.0,
        help="Std-dev half of the blank-frame test (default 10.0)",
    )
    out = sp.add_argument_group("results file")
    out.add_argument(
        "--json-out", default="results.json",
        help="Per-event results file, rewritten after every event (default results.json)",
    )
    mode = out.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume", action="store_true",
        help="Continue the scan in --json-out: skip events already in it (failed ones "
             "are retried). Refuses if the file was scanned with different settings.",
    )
    mode.add_argument("--force", action="store_true", help="Overwrite an existing --json-out")
    sp.add_argument("-v", "--verbose", action="store_true", help="Print per-frame diff metrics")
    sp.set_defaults(func=cmd_scan)

    # download
    sp = sub.add_parser(
        "download",
        help="Pre-fetch event frames into the cache dir (so a later scan reads from disk).",
    )
    sp.add_argument("--event", type=int, help="Download a single event ID (overrides the filters below)")
    sp.add_argument("--monitor", type=int, help="Monitor ID")
    sp.add_argument(
        "--start", type=zm_time,
        help="StartTime >= (ZM server local time, 'YYYY-MM-DD HH:MM:SS')",
    )
    sp.add_argument(
        "--end", type=zm_time,
        help="StartTime <= (ZM server local time, 'YYYY-MM-DD HH:MM:SS')",
    )
    sp.add_argument("--min-duration", type=float, help="Only events at least N seconds long")
    sp.add_argument(
        "--frame-type", choices=["all", "alarm"], default="all",
        help="Download the full frame range or only ZM 'alarm' frames (default all). "
             "Use the same value you will pass to 'scan'.",
    )
    sp.add_argument(
        "--sample-every", type=int, default=1,
        help="Download only every Nth frame (default 1 = all). Use the same value you "
             "will pass to 'scan', or the default so any scan sampling hits the cache.",
    )
    sp.add_argument(
        "--workers", type=int, default=4,
        help="Parallel frame downloads (default 4). Each concurrent request spawns a "
             "zms process on the ZoneMinder server, so raising this trades server load "
             "for wall-clock time; 8 is reasonable on a healthy box, 1 disables threading.",
    )
    sp.set_defaults(func=cmd_download)

    # matches
    sp = sub.add_parser(
        "matches",
        help="Symlink the peak frame of each flagged event into one directory for review.",
    )
    sp.add_argument(
        "--results", default="results.json",
        help="Scan results JSON written by 'scan' (default results.json)",
    )
    sp.add_argument(
        "--min-fraction", type=float, default=0.02,
        help="Only link events whose peak ROI change was at least this fraction "
             "(default 0.02 = 2%%). Re-filter without re-scanning.",
    )
    sp.add_argument("--top", type=int, help="Link at most N events (highest peak first)")
    sp.add_argument(
        "-o", "--out", default="matches",
        help="Directory to create the symlinks in (default matches/)",
    )
    sp.add_argument(
        "--clear", action="store_true",
        help="Remove existing symlinks from the output directory first (never real files)",
    )
    sp.add_argument(
        "--no-fetch", action="store_true",
        help="Don't download peak frames missing from the cache; skip them instead",
    )
    sp.set_defaults(func=cmd_matches)

    return p


def main(argv: Iterable[str] | None = None) -> int:
    # Stream output line-by-line even when stdout is piped (e.g. into `tee` or a
    # log file). Without this, Python block-buffers a non-TTY stdout and the
    # per-frame/per-event progress would not appear until the buffer fills.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
