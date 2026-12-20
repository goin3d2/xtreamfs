#!/usr/bin/env python3
"""
xtreamfs - expose an Xtream Codes VOD catalog as a read-only folder of
video files that Plex can scan and play.

  <mount>/Movies/Title (Year) {tmdb-123}/Title (Year).mkv
  <mount>/TV/Show (Year) {tmdb-456}/Season 01/Show - S01E01.mkv

Reads are streamed from the provider with HTTP range requests. Only the
categories you choose are included, and the number of simultaneous
provider connections is capped.

Configuration is by environment variable (see README.md).
Run with --list-categories to print the category IDs your provider offers.
"""

import bisect
import collections
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import threading
import time
import uuid
import weakref
from collections import OrderedDict, deque
from errno import EIO, ENOENT

import requests

try:
    import mfusepy as fuse
except ImportError:  # pragma: no cover
    import fuse  # fusepy

log = logging.getLogger("xtreamfs")

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


# Settings that can be changed from the web page. They're saved in
# <CACHE_DIR>/settings.json and take precedence over .env. The provider login
# and paths are never editable there.
EDITABLE = {
    "MOVIE_CATEGORIES", "SERIES_CATEGORIES", "MOVIE_EXCLUDE", "SERIES_EXCLUDE",
    "MOVIE_FOLDERS", "SERIES_FOLDERS", "MOVIE_OVERRIDES", "SERIES_OVERRIDES",
    "MOVIE_CATEGORY_FOLDERS", "SERIES_CATEGORY_FOLDERS", "REFRESH_HOURS",
    "SHRINK_GUARD_PERCENT", "SHRINK_GUARD_MIN", "STRIP_PREFIX", "API_DELAY",
    "STRM_NFO", "STRM_NFO_LOCK", "MOVIE_DETAILS", "MOVIE_DETAILS_SKIP", "MOVIE_ARTWORK", "UNAVAILABLE_RETRY_HOURS", "REDIRECT_CACHE_MINUTES",
    "SERIES_THEMES", "TMDB_API_KEY", "THEME_LOOKUPS", "THEME_RETRY_DAYS",
    "MAX_STREAMS", "USER_AGENT", "CACHE_MB", "CACHE_EDGE_MB", "STATS_INTERVAL",
    "PREFETCH", "PREFETCH_HEAD_MB", "PREFETCH_TAIL_MB", "PREFETCH_WORKERS", "LOG_LEVEL",
    "READ_AHEAD_MB", "READ_AHEAD_START_MB", "READ_AHEAD_DISK_MB", "QUICK_STALL_SECONDS", "RECONNECT_TRIES",
    "MAIN_STREAMS", "MOUNT_STREAMS", "ACCOUNT_ORDER", "MAIN_PROXY", "MOUNT_PROXY", "PROXY_MIN_MBPS", "COPY_LIMIT_MBPS",
    "PLEX_URL", "PLEX_TOKEN", "PLEX_PATH", "PLEX_SCAN_MAX",
    "EMBY_URL", "EMBY_KEY", "EMBY_PATH", "EMBY_MOUNT_PATH", "POSTEROVERLAY_URL", "POSTEROVERLAY_SERVER",
}
# The provider login can also be saved from the page (its own section, never
# shown back), so a first start can be set up entirely from the browser.
CREDENTIALS = {"XTREAM_URL", "XTREAM_USER", "XTREAM_PASS", "MOUNT_USER", "MOUNT_PASS"}
SETTINGS = {}


def settings_path():
    return os.path.join(os.environ.get("CACHE_DIR", "/config"), "settings.json")


def load_settings():
    global SETTINGS
    try:
        with open(settings_path()) as f:
            data = json.load(f)
        SETTINGS = {k: str(v) for k, v in data.items()
                    if k in EDITABLE | CREDENTIALS and v is not None}
    except (OSError, ValueError):
        SETTINGS = {}


def env(name, default=None, required=False):
    v = SETTINGS[name] if name in SETTINGS else os.environ.get(name, default)
    if required and not v:
        sys.exit(f"Missing required environment variable {name}")
    return v


# What the web page shows: the current refresh step, the last result, etc.
STATUS = {"phase": "idle", "detail": "", "done": 0, "total": 0, "eta": None,
          "started": None, "next_at": None, "last": None, "shrink": None,
          "changes": [], "strm": None, "provider": None}


def set_phase(phase, detail="", done=0, total=0, eta=None):
    STATUS.update(phase=phase, detail=detail, done=done, total=total, eta=eta)


def episode_count(show):
    eps = (show.get("_info") or {}).get("episodes") or {}
    groups = eps.values() if isinstance(eps, dict) else eps
    return sum(len(g or []) for g in groups)


class RingLog(logging.Handler):
    """Keeps the most recent log lines in memory for the web page."""

    def __init__(self, size=3000):
        super().__init__()
        self.lines = collections.deque(maxlen=size)
        self.seq = 0
        self.ring_lock = threading.Lock()  # logging.Handler already uses self.lock

    def emit(self, record):
        try:
            line = self.format(record)
        except Exception:
            return
        with self.ring_lock:
            self.seq += 1
            self.lines.append((self.seq, record.levelname, line))

    def since(self, after, limit=1000):
        with self.ring_lock:
            out = [x for x in self.lines if x[0] > after][-limit:]
            seq = self.seq
        # Mask again on the way out, in case a login was added after a line was logged.
        return [(n, lv, scrub(t)) for n, lv, t in out], seq


RING = RingLog()
SECRETS = []  # provider login, masked anywhere it could be shown


def scrub(text):
    text = str(text)
    for secret in SECRETS:
        text = text.replace(secret, "***")
    return text


class Config:
    def has_login(self):
        return bool(self.url and self.user and self.password)

    def __init__(self):
        self.url = (env("XTREAM_URL", "") or "").strip().rstrip("/")
        self.user = (env("XTREAM_USER", "") or "").strip()
        self.password = env("XTREAM_PASS", "") or ""
        # Optional second account on the same provider, used only for streaming through the mount
        # (Plex). The catalog and the .strm files keep using XTREAM_USER, so switching the mount to
        # another account doesn't rewrite any .strm file. Each account has its own connection limit.
        self.mount_user = (env("MOUNT_USER", "") or "").strip()
        self.mount_password = env("MOUNT_PASS", "") or ""
        self.mount = env("MOUNT_POINT", "/mnt/xtream")
        # MOUNT=0 skips the FUSE mount (for Emby/Jellyfin only): xtreamfs then
        # just keeps the .strm copy up to date.
        self.mount_enabled = os.environ.get("MOUNT", "1").strip() != "0"
        self.cache_dir = env("CACHE_DIR", "/config")
        # Category IDs or names, or "all" for every category the provider has
        # (including ones it adds later). *_EXCLUDE removes categories from "all".
        self.movie_cats = self._list(env("MOVIE_CATEGORIES", ""))
        self.series_cats = self._list(env("SERIES_CATEGORIES", ""))
        self.movie_exclude = self._list(env("MOVIE_EXCLUDE", ""))
        self.series_exclude = self._list(env("SERIES_EXCLUDE", ""))
        # Categories that get their own top-level folder, e.g. "843=Anime".
        self.movie_folders = self._map(env("MOVIE_FOLDERS", ""))
        self.series_folders = self._map(env("SERIES_FOLDERS", ""))
        # Individual titles sent to a folder by TMDB ID, whatever their category,
        # e.g. "31910,46260=Anime;1234=Kids".
        self.overrides = {"movies": self._overrides(env("MOVIE_OVERRIDES", "")),
                          "series": self._overrides(env("SERIES_OVERRIDES", ""))}
        for cid in self.movie_folders:
            if cid not in self.movie_cats:
                self.movie_cats.append(cid)
        for cid in self.series_folders:
            if cid not in self.series_cats:
                self.series_cats.append(cid)
        self.refresh_hours = float(env("REFRESH_HOURS", "12"))
        # Refuse a refresh that would remove more than this share of movies or
        # of shows (0 turns the check off).
        self.shrink_guard = float(env("SHRINK_GUARD_PERCENT", "25"))
        # Put movies in one subfolder per provider category: Movies/<Category>/<Title>.
        self.movie_layout = "category" if env("MOVIE_CATEGORY_FOLDERS", "0") == "1" else "flat"
        # Same for shows: TV/<Category>/<Show>.
        self.series_layout = "category" if env("SERIES_CATEGORY_FOLDERS", "0") == "1" else "flat"
        # Optional folder that gets a .strm copy of the whole tree (for Emby/Jellyfin).
        self.strm_dir = env("STRM_DIR", "").rstrip("/")
        # The .strm folder as the media server sees it, written into categories.json so
        # Emby Collections can match titles by path. Defaults to STRM_DIR.
        self.index_root = env("EMBY_STRM_PATH", "").rstrip("/")
        if not self.mount_enabled and not self.strm_dir:
            self.strm_dir = "/strm"  # without the mount, the .strm copy is the only output
        # Also write .nfo metadata files next to the .strm files, from the provider's catalog.
        self.strm_nfo = env("STRM_NFO", "0") == "1"
        # Mark those .nfo files locked, so the media server leaves the titles alone.
        self.strm_nfo_lock = env("STRM_NFO_LOCK", "0") == "1"
        # Ask the provider for each movie's full details (plot, genres, cast, runtime,
        # backdrop...) once, cache them, and write them into the movies' .nfo files.
        self.movie_details = env("MOVIE_DETAILS", "0") == "1"
        # Download each movie's poster and backdrop into its folder (poster.jpg, fanart.jpg).
        self.movie_artwork = env("MOVIE_ARTWORK", "0") == "1"
        # Movie categories (IDs or names) whose films don't get full details fetched.
        # A film listed in other categories as well still gets them.
        self.movie_details_skip = self._list(env("MOVIE_DETAILS_SKIP", ""))
        # Put each show's theme song (theme.mp3, from Plex's theme server) in its .strm folder,
        # so Emby/Jellyfin play it while browsing. Needs a TMDB key to find TVDB ids.
        self.series_themes = env("SERIES_THEMES", "0") == "1"
        self.tmdb_key = (env("TMDB_API_KEY", "") or "").strip()
        self.theme_lookups = max(0, int(env("THEME_LOOKUPS", "500")))
        self.theme_retry_days = max(1.0, float(env("THEME_RETRY_DAYS", "30")))
        self.shrink_guard_min = int(env("SHRINK_GUARD_MIN", "50"))  # ignore tiny libraries
        self.max_streams = max(1, int(env("MAX_STREAMS", "1")))
        # With a second account (MOUNT_USER): how many connections xtreamfs may use on each
        # account (0 = the provider's limit for it), and which account new streams try first.
        self.main_streams = max(0, int(float(env("MAIN_STREAMS", "0") or 0)))
        self.mount_streams = max(0, int(float(env("MOUNT_STREAMS", "0") or 0)))
        self.account_order = "main" if (env("ACCOUNT_ORDER", "mount") or "").strip().lower() == "main" else "mount"
        # Send an account's streaming through an HTTP proxy, such as a VPN container's
        # (http://host:8888). Empty = direct. If the proxy stops answering, that account
        # goes direct until it's back.
        self.main_proxy = (env("MAIN_PROXY", "") or "").strip()
        self.mount_proxy = (env("MOUNT_PROXY", "") or "").strip()
        # A proxy that delivers less than this (MB/s, while actually downloading) is
        # treated as broken: streaming goes direct for 30 minutes (0 = don't check).
        self.proxy_min_mbps = max(0.0, float(env("PROXY_MIN_MBPS", "5") or 0))
        # A file read far faster than any video plays is being copied: while something is
        # playing, its read-ahead downloads at most this fast (MB/s), leaving the rest of
        # the bandwidth to the player (0 = no limit).
        self.copy_limit_mbps = max(0.0, float(env("COPY_LIMIT_MBPS", "30") or 0))
        self.user_agent = env("USER_AGENT", "VLC/3.0.20 LibVLC/3.0.20")
        self.strip_prefix = env("STRIP_PREFIX", "1") == "1"
        self.api_delay = float(env("API_DELAY", "0.3"))
        self.redirect_ttl = float(env("REDIRECT_CACHE_MINUTES", "20")) * 60
        self.unavailable_retry = float(env("UNAVAILABLE_RETRY_HOURS", "24")) * 3600
        self.cache_mb = max(0, int(env("CACHE_MB", "256")))
        self.cache_edge_mb = max(0, int(env("CACHE_EDGE_MB", "8")))
        self.stats_interval = float(env("STATS_INTERVAL", "60"))
        # When a file is opened, fetch the start and end of the next few files in
        # the same show in the background, so Plex's media analysis of them is
        # served from memory (0 = off).
        self.prefetch = max(0, int(float(env("PREFETCH", "0") or 0)))
        self.prefetch_head_mb = max(0.0, float(env("PREFETCH_HEAD_MB", "3")))
        self.prefetch_tail_mb = max(0.0, float(env("PREFETCH_TAIL_MB", "1")))
        # How many files are pre-fetched at once (each uses a free provider connection).
        self.prefetch_workers = max(1, int(float(env("PREFETCH_WORKERS", "2") or 2)))
        # During playback, keep reading this far ahead of the player on the same
        # provider connection, so a slow or dropped connection doesn't stall it (0 = off).
        self.read_ahead_mb = max(0.0, float(env("READ_AHEAD_MB", "64") or 0))
        # Only once a file has been read straight through this far, so scans and
        # media analysis (short reads) don't download more than they need.
        self.read_ahead_start_mb = max(0.0, float(env("READ_AHEAD_START_MB", "16") or 0))
        # While a file plays, keep reading this far ahead into a file on disk (in
        # CACHE_DIR/readahead), so minutes of a high-bitrate file are buffered and a provider
        # stall doesn't reach the player. Used when larger than READ_AHEAD_MB (0 = memory only).
        self.read_ahead_disk_mb = max(0.0, float(env("READ_AHEAD_DISK_MB", "4096") or 0))
        # While a player waits (or little is buffered), a provider connection silent this long
        # is dropped and picked up again on the other account at once (0 = wait the full
        # STREAM_TIMEOUT, then retry on the same account first).
        self.quick_stall = max(0.0, float(env("QUICK_STALL_SECONDS", "3") or 0))
        # When a provider connection drops mid-file, reconnect this many times
        # (waiting 1, 2, 4, 8, 15 s) before giving up.
        self.reconnect_tries = max(0, int(float(env("RECONNECT_TRIES", "5") or 0)))
        # Tell Plex which folders changed after each refresh, so it scans just those
        # (a FUSE mount sends no change notifications). Off unless both are set.
        self.plex_url = (env("PLEX_URL", "") or "").strip().rstrip("/")
        self.plex_token = (env("PLEX_TOKEN", "") or "").strip()
        # How Plex sees the mount (its path inside the Plex container), e.g. /xtream.
        self.plex_path = (env("PLEX_PATH", "") or "").strip().rstrip("/") or \
            self.mount.rstrip("/")
        # More changed folders than this in one library: scan the whole library instead.
        self.plex_scan_max = max(1, int(float(env("PLEX_SCAN_MAX", "300") or 300)))
        if len(self.plex_token) >= 3 and self.plex_token not in SECRETS:
            SECRETS.append(self.plex_token)
        # Tell Emby (or Jellyfin) which .strm folders each sync changed, so it picks them up
        # without a full library scan. Off unless both are set.
        self.emby_url = (env("EMBY_URL", "") or "").strip().rstrip("/")
        self.emby_key = (env("EMBY_KEY", "") or "").strip()
        # How Emby sees the .strm folder (its path inside the Emby container), e.g. /vod.
        self.emby_path = (env("EMBY_PATH", "") or "").strip().rstrip("/")
        # How Emby sees the mount, for libraries that play from it, e.g. /vodmount.
        self.emby_mount_path = (env("EMBY_MOUNT_PATH", "") or "").strip().rstrip("/")
        if len(self.emby_key) >= 3 and self.emby_key not in SECRETS:
            SECRETS.append(self.emby_key)
        # Titles Emby added while a library scan was running get no details (Emby holds their
        # refresh until the scan ends, then forgets it). Every so often, with no scan running,
        # ask Emby to refresh new movies and shows that still have no description or poster.
        self.emby_fill_details = (env("EMBY_FILL_DETAILS", "true") or "").strip().lower() not in ("0", "false", "no", "off")
        # posteroverlay (poster overlays and missing artwork): asked for a run after each sync that added
        # titles, so new ones get their poster within minutes instead of at its next scheduled run.
        self.posteroverlay_url = (env("POSTEROVERLAY_URL", "") or "").strip().rstrip("/")
        # Its server id for Emby (blank: every server set up in posteroverlay).
        self.posteroverlay_server = (env("POSTEROVERLAY_SERVER", "") or "").strip()

    @staticmethod
    def _list(s):
        return [x.strip() for x in s.split(",") if x.strip()]

    @staticmethod
    def _overrides(s):
        out = {}
        for group in s.split(";"):
            if "=" not in group:
                continue
            ids, folder = group.rsplit("=", 1)
            folder = folder.strip()
            if not folder:
                continue
            for tid in ids.split(","):
                tid = tid.strip()
                if tid.isdigit():
                    out[tid] = safe(folder)
        return out

    @staticmethod
    def _map(s):
        out = {}
        for part in s.split(","):
            if "=" in part:
                cid, folder = part.split("=", 1)
                if cid.strip() and folder.strip():
                    out[cid.strip()] = safe(folder.strip())
        return out


# --------------------------------------------------------------------------
# Xtream API
# --------------------------------------------------------------------------


class Xtream:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers["User-Agent"] = cfg.user_agent

    def api(self, action, **params):
        p = {"username": self.cfg.user, "password": self.cfg.password,
             "action": action, **params}
        r = self.s.get(f"{self.cfg.url}/player_api.php", params=p, timeout=60)
        r.raise_for_status()
        data = r.json()
        time.sleep(self.cfg.api_delay)
        return data

    def movie_url(self, sid, ext):
        c = self.cfg
        return f"{c.url}/movie/{c.user}/{c.password}/{sid}.{ext}"

    def episode_url(self, eid, ext):
        c = self.cfg
        return f"{c.url}/series/{c.user}/{c.password}/{eid}.{ext}"


def is_all(wanted):
    return any(w.strip().lower() == "all" for w in wanted)


def resolve_categories(wanted, available, exclude=(), quiet=False):
    """Match wanted entries (IDs or names, case-insensitive, or "all") to
    category IDs, minus any excluded ones."""
    if not wanted:
        return []
    by_id = {str(c["category_id"]): c for c in available}
    by_name = {str(c.get("category_name", "")).strip().lower(): c for c in available}
    out = []
    if is_all(wanted):
        out = list(by_id)
    for w in wanted:
        if w.strip().lower() == "all":
            continue
        c = by_id.get(w) or by_name.get(w.lower())
        if c:
            if str(c["category_id"]) not in out:
                out.append(str(c["category_id"]))
        elif not quiet:
            log.warning("Category %r not found at provider; skipping", w)
    drop = set()
    for x in exclude:
        c = by_id.get(x) or by_name.get(x.lower())
        if c:
            drop.add(str(c["category_id"]))
    return [cid for cid in out if cid not in drop]


def folder_for(mapping, cid, name):
    """A category's own folder, looked up by ID or by name (case-insensitive)."""
    if not mapping:
        return None
    if cid in mapping:
        return mapping[cid]
    lname = str(name or "").strip().lower()
    for k, v in mapping.items():
        if k.strip().lower() == lname:
            return v
    return None


def report_category_changes(kind, old, new, selected_all):
    """Log categories the provider added or removed since the last refresh."""
    if old is None:
        return
    added = [f"{i} {new[i]}" for i in new if i not in old]
    removed = [f"{i} {old[i]}" for i in old if i not in new]
    if added or removed:
        STATUS["changes"] = (STATUS["changes"] + [{"time": int(time.time()), "kind": kind,
                                                   "added": added, "removed": removed}])[-20:]
    if added:
        log.info("Provider added %s categories: %s%s", kind, ", ".join(added),
                 "" if selected_all else
                 f" (not included; add them or set {kind.upper()}_CATEGORIES=all)")
    if removed:
        log.warning("Provider removed %s categories: %s", kind, ", ".join(removed))


# --------------------------------------------------------------------------
# Naming
# --------------------------------------------------------------------------

PREFIX_RE = re.compile(
    r"^\s*(?:\|[^|]{1,12}\|\s*|\[[^\]]{1,12}\]\s*|[A-Z0-9]{2,5}\s*[-:|]\s+"
    r"|(?:4K|UHD)\s+)+")
QUALITY_RE = re.compile(r"^\s*(?:4K|UHD)\b", re.I)
YEAR_RE = re.compile(r"[\(\[]?\b(19\d{2}|20\d{2})\b[\)\]]?")
BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def clean_title(name, strip_prefix=True):
    name = (name or "").strip()
    if strip_prefix:
        name = PREFIX_RE.sub("", name)
    return name.strip()


def split_year(title, year_field=None):
    year = None
    if year_field:
        m = re.search(r"(19\d{2}|20\d{2})", str(year_field))
        if m:
            year = m.group(1)
    m = None
    for m in YEAR_RE.finditer(title):
        pass
    if m:  # last year-looking token in the title
        year = year or m.group(1)
        title = (title[: m.start()] + title[m.end():])
    title = re.sub(r"\s{2,}", " ", title).strip(" -._")
    return title, year


def safe(s):
    s = re.sub(r"\s*:\s+", " - ", s)  # "Alien: Romulus" -> "Alien - Romulus"
    s = BAD_CHARS.sub(" ", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" .")
    return s or "Unknown"


def tmdb_of(item):
    """Providers use either "tmdb_id" or "tmdb" for the TMDB ID."""
    return item.get("tmdb_id") or item.get("tmdb")


def tmdb_tag(v):
    v = str(v or "").strip()
    return f" {{tmdb-{v}}}" if v.isdigit() and v != "0" else ""


def ext_of(v, default="mkv"):
    v = str(v or "").strip().lstrip(".").lower()
    return v if re.fullmatch(r"[a-z0-9]{2,4}", v) else default


# --------------------------------------------------------------------------
# Catalog -> tree
# --------------------------------------------------------------------------


class Entry:
    __slots__ = ("url", "key", "mtime", "meta")

    def __init__(self, url, key, mtime, meta=None):
        self.url = url
        self.key = key      # stable cache key for size lookups
        self.mtime = mtime
        self.meta = meta    # catalog records for .nfo files: ("m", movie) or ("e", episode, show)


class Tree:
    def __init__(self):
        self.dirs = {"/": set()}
        self.files = {}
        self.dir_mtime = {}

    def finish(self):
        """Give each folder the newest timestamp of anything inside it, so a
        folder only looks changed when its contents change."""
        for path, e in self.files.items():
            d = path.rsplit("/", 1)[0] or "/"
            while True:
                if self.dir_mtime.get(d, 0) < e.mtime:
                    self.dir_mtime[d] = e.mtime
                if d == "/":
                    break
                d = d.rsplit("/", 1)[0] or "/"

    def add_file(self, path, entry):
        parts = path.strip("/").split("/")
        cur = ""
        for p in parts[:-1]:
            parent = cur or "/"
            cur = f"{cur}/{p}"
            self.dirs.setdefault(parent, set()).add(p)
            self.dirs.setdefault(cur, set())
        self.dirs.setdefault(cur or "/", set()).add(parts[-1])
        self.files[path] = entry

    def unique(self, path):
        if path not in self.dirs and path not in self.files:
            return path
        i = 2
        while f"{path} ({i})" in self.dirs:
            i += 1
        return f"{path} ({i})"


def to_int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def to_ts(v, default):
    """Unix timestamp from the API, ignoring missing or nonsense values."""
    t = to_int(v, 0)
    return t if t > 946684800 else default  # after 2000-01-01


NAMING_VERSION = 2  # bump when the naming rules change


def build_tree(catalog, xt: Xtream, strip_prefix=True, state=None, overrides=None,
               movie_layout="flat", series_layout="flat"):
    """Build the folder tree from a catalog.

    `state` remembers, from earlier builds, the path each title was given and
    when it was first seen. Reusing them keeps unchanged titles identical
    between refreshes (same path, same timestamps), so Plex doesn't treat
    them as new or modified. Returns (tree, new_state).
    """
    state = state or {}
    overrides = overrides or {}
    movie_over = overrides.get("movies", {})
    series_over = overrides.get("series", {})
    # When the naming rules change, rename everything once to the new scheme.
    old_paths = state.get("paths", {}) if state.get("naming") == NAMING_VERSION else {}
    # Switching between flat and per-category movie folders re-places every movie once.
    if state.get("movie_layout", "flat") != movie_layout:
        old_paths = {k: v for k, v in old_paths.items() if not k.startswith("m")}
    # Likewise for shows.
    if state.get("series_layout", "flat") != series_layout:
        old_paths = {k: v for k, v in old_paths.items() if not k.startswith("s")}
    movie_cat_names = (catalog.get("categories") or {}).get("movie", {})
    series_cat_names = (catalog.get("categories") or {}).get("series", {})
    old_seen = state.get("first_seen", {})
    paths, first_seen = {}, {}
    now = int(time.time())

    def seen(key, provider_ts):
        t = old_seen.get(key) or to_ts(provider_ts, 0) or now
        first_seen[key] = t
        return t

    tree = Tree()
    tree.dirs["/"].update({"Movies", "TV"})
    tree.dirs.setdefault("/Movies", set())
    tree.dirs.setdefault("/TV", set())

    # ---- Movies ------------------------------------------------------------
    # The same title listed twice by the provider (e.g. two qualities) goes in
    # one folder as separate files, which Plex shows as versions of one movie.
    movies, seen_ids = [], set()
    for m in catalog.get("movies", []):
        sid = m.get("stream_id")
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        movies.append(m)
    # Titles that already have a path go first, so they keep it.
    # Regular copies before 4K ones, so the 4K copy is the one labelled "- 4K".
    movies.sort(key=lambda m: (f"m{m.get('stream_id')}" not in old_paths,
                               bool(QUALITY_RE.match(str(m.get("name") or "")))))
    for m in movies:
        sid = m.get("stream_id")
        key = f"m{sid}"
        ext = ext_of(m.get("container_extension"))
        root = movie_over.get(str(tmdb_of(m) or "")) or m.get("_folder") or "Movies"
        tree.dirs["/"].add(root)
        tree.dirs.setdefault(f"/{root}", set())
        path = old_paths.get(key)
        if not path or path in tree.files or not path.startswith(f"/{root}/"):
            title, year = split_year(clean_title(m.get("name"), strip_prefix),
                                     m.get("year") or m.get("releaseDate"))
            base = safe(f"{title} ({year})" if year else title)
            parent = f"/{root}"
            if movie_layout == "category" and root == "Movies":
                # Movies/<category name>/<title>: each title has one provider category.
                cat = (movie_cat_names.get(str(m.get("category_id") or ""))
                       or movie_cat_names.get(str(m.get("_cat") or "")) or "Other")
                parent = f"/{root}/{safe(cat)}"
            folder = f"{parent}/{safe(base + tmdb_tag(tmdb_of(m)))}"
            label = "4K" if QUALITY_RE.match(str(m.get("name") or "")) else None
            path = f"{folder}/{base}.{ext}"
            if label and path in tree.files:
                path = f"{folder}/{base} - {label}.{ext}"
            if path in tree.files:
                path = f"{folder}/{base} - {sid}.{ext}"
        paths[key] = path
        tree.add_file(path, Entry(xt.movie_url(sid, ext), key,
                                  seen(key, m.get("added")), ("m", m)))

    # ---- Series --------------------------------------------------------------
    # The same show listed more than once by the provider (a 4K and a regular
    # copy, say) goes in one folder, with the extra copies' episodes labelled
    # ("Show - S01E01 - 4K"); Plex and Emby show them as versions of one episode.
    shows = [s for s in catalog.get("series", []) if (s.get("_info") or {}).get("episodes")]

    def show_root(s):
        return series_over.get(str(tmdb_of(s) or "")) or s.get("_folder") or "TV"

    def copy_label(s):
        cat = series_cat_names.get(str(s.get("category_id") or ""), "")
        if re.search(r"dolby\s*vision", cat, re.I):
            return "4K DV"
        if QUALITY_RE.match(cat) or QUALITY_RE.match(str(s.get("name") or "")):
            return "4K"
        return None

    groups = OrderedDict()
    for s in shows:
        t = str(tmdb_of(s) or "").strip()
        ident = t if t.isdigit() and t != "0" else f"sid{s.get('series_id')}"
        groups.setdefault((show_root(s), ident), []).append(s)
    group_list = []
    for (root, _), members in groups.items():
        # The regular copy first (it gets the unlabelled files), then any copy
        # that already had a path.
        members.sort(key=lambda m: (copy_label(m) is not None,
                                    f"s{m.get('series_id')}" not in old_paths))
        group_list.append((root, members))
    # Shows that already have a path go first, so they keep it.
    group_list.sort(key=lambda g: not any(f"s{m.get('series_id')}" in old_paths for m in g[1]))

    for root, members in group_list:
        s = members[0]
        title, year = split_year(clean_title(s.get("name"), strip_prefix),
                                 s.get("year") or s.get("releaseDate"))
        tree.dirs["/"].add(root)
        tree.dirs.setdefault(f"/{root}", set())
        # Reuse an earlier folder of any copy, preferring one without a "(2)" suffix.
        olds = [old_paths.get(f"s{m.get('series_id')}") for m in members]
        olds = [f for f in olds if f and f not in tree.dirs and f.startswith(f"/{root}/")]
        olds.sort(key=lambda f: bool(re.search(r" \(\d+\)$", f)))
        folder = olds[0] if olds else None
        if not folder:
            show = safe(f"{title} ({year})" if year else title)
            parent = f"/{root}"
            if series_layout == "category" and root == "TV":
                # TV/<category name>/<show>: each show is filed under one category.
                cat = series_cat_names.get(str(s.get("category_id") or "")) or "Other"
                parent = f"/{root}/{safe(cat)}"
            folder = tree.unique(f"{parent}/{safe(show + tmdb_tag(tmdb_of(s)))}")
        # Register the show folder and any category folder above it.
        parent, name = folder.rsplit("/", 1)
        if parent != f"/{root}":
            tree.dirs[f"/{root}"].add(parent.rsplit("/", 1)[1])
        tree.dirs.setdefault(parent, set()).add(name)
        tree.dirs.setdefault(folder, set())
        # Episode file names come from the show folder, so they stay stable too.
        ep_title = folder.rsplit("/", 1)[1]
        ep_title = re.sub(r"\s*\{tmdb-\d+\}$", "", ep_title)
        ep_title = re.sub(r"\s*\((19|20)\d{2}\)( \(\d+\))?$", "", ep_title) or title
        for i, m in enumerate(members):
            paths[f"s{m.get('series_id')}"] = folder
            label = copy_label(m) if i else None
            episodes = m["_info"]["episodes"]
            if isinstance(episodes, list):  # some panels return a list of lists
                episodes = {str(n + 1): v for n, v in enumerate(episodes)}
            for season_key, eps in episodes.items():
                for ep in eps or []:
                    eid = ep.get("id")
                    key = f"e{eid}"
                    season = to_int(ep.get("season") or season_key, 0)
                    num = to_int(ep.get("episode_num"), 0)
                    ext = ext_of(ep.get("container_extension"))
                    base = f"{ep_title} - S{season:02d}E{num:02d}" + (f" - {label}" if label else "")
                    path = f"{folder}/Season {season:02d}/{safe(base + '.' + ext)}"
                    if path in tree.files:
                        path = path[: -len(ext) - 1] + f" - {eid}.{ext}"
                    tree.add_file(path, Entry(
                        xt.episode_url(eid, ext), key,
                        seen(key, ep.get("added") or m.get("last_modified")), ("e", ep, m)))

    tree.finish()
    dirs = settle_dir_times(tree, state.get("dirs"), now)
    return tree, {"naming": NAMING_VERSION, "movie_layout": movie_layout,
                  "series_layout": series_layout, "paths": paths,
                  "first_seen": first_seen, "dirs": dirs}


def settle_dir_times(tree, old_dirs, now):
    """Make a folder's date change whenever something is added to or removed
    from it (including a show moved in from another folder), and keep it
    unchanged otherwise. Plex skips folders whose date hasn't changed, so this
    is what lets it find moved and new titles without re-reading everything.
    Returns {folder: [contents fingerprint, date]} to remember for next time.
    """
    sigs = {d: hashlib.md5("\0".join(sorted(names)).encode("utf-8", "surrogateescape")).hexdigest()
            for d, names in tree.dirs.items()}
    if old_dirs is None:  # first run with this feature: keep the dates as built
        return {d: [sigs[d], tree.dir_mtime.get(d, now)] for d in sigs}
    changed = {d for d in sigs if d not in old_dirs or old_dirs[d][0] != sigs[d]}
    for d in list(changed):  # parents of a changed folder count as changed too
        while d != "/":
            d = d.rsplit("/", 1)[0] or "/"
            changed.add(d)
    out = {}
    for d, sig in sigs.items():
        if d in changed:
            t = max(now, tree.dir_mtime.get(d, 0))
        else:
            t = max(old_dirs[d][1], tree.dir_mtime.get(d, 0))
        tree.dir_mtime[d] = t
        out[d] = [sig, t]
    return out


def catalog_key(cfg: Config):
    """The category selection a catalog was built from."""
    return {"movies": cfg.movie_cats, "series": cfg.series_cats,
            "movie_exclude": cfg.movie_exclude, "series_exclude": cfg.series_exclude,
            "movie_folders": cfg.movie_folders,
            "series_folders": cfg.series_folders}


def add_cat(item, cid):
    """Record another category a title is listed in (titles can be in several)."""
    cats = item.setdefault("_cats", [])
    if cid not in cats:
        cats.append(cid)


def item_cats(item):
    """Every category of a title; catalogs from older versions only kept the first."""
    cats = item.get("_cats")
    if not cats:
        first = item.get("_cat") or item.get("category_id")
        cats = [first] if first not in (None, "") else []
    return [str(c) for c in cats]


def category_index(catalog, state, root):
    """categories.json: which provider categories each title is in, by the path the
    media server sees and by TMDB ID. Read by Emby Collections. Movie paths are the
    .strm file, series paths the show folder. Same format as xtreamfs-emby writes."""
    root = (root or "").rstrip("/")
    paths = state.get("paths", {})
    names = catalog.get("categories") or {}

    def build(items, kind, prefix, path_of):
        out, done = {}, set()
        for it in items:
            rel = paths.get(f"{prefix}{it.get(id_key[kind])}")
            if not rel:
                continue
            path = root + "/" + path_of(rel).lstrip("/")
            tmdb = str(tmdb_of(it) or "").strip()
            for cid in item_cats(it):
                if (cid, path) in done:  # merged copies of a show share a folder
                    continue
                done.add((cid, path))
                entry = out.setdefault(cid, {"name": (names.get(kind) or {}).get(cid, cid), "items": []})
                row = {"path": path}
                if tmdb.isdigit() and tmdb != "0":
                    row["tmdb"] = tmdb
                entry["items"].append(row)
        return out

    id_key = {"movie": "stream_id", "series": "series_id"}
    return {"version": 1, "updated": int(time.time()), "root": root,
            "movies": build(catalog.get("movies") or [], "movie", "m",
                            lambda rel: os.path.splitext(rel)[0] + ".strm"),
            "series": build(catalog.get("series") or [], "series", "s", lambda rel: rel)}


def fetch_catalog(cfg: Config, xt: Xtream, old_catalog=None):
    """Pull the selected categories from the provider."""
    catalog = {"movies": [], "series": [], "fetched": int(time.time()),
               "cats": catalog_key(cfg), "categories": {},
               "counts": {"movie": {}, "series": {}}}
    old_cats = (old_catalog or {}).get("categories", {})

    if cfg.movie_cats:
        available = xt.api("get_vod_categories") or []
        names = {str(c["category_id"]): c.get("category_name", "") for c in available}
        catalog["categories"]["movie"] = names
        report_category_changes("movie", old_cats.get("movie"), names, is_all(cfg.movie_cats))
        cats = resolve_categories(cfg.movie_cats, available, cfg.movie_exclude)
        movies = {}
        for n, cid in enumerate(cats, 1):
            set_phase("movies", names.get(cid, cid), n - 1, len(cats))
            items = xt.api("get_vod_streams", category_id=cid) or []
            catalog["counts"]["movie"][cid] = len(items)
            log.info("Movies category %s (%s): %d titles", cid, names.get(cid, ""), len(items))
            folder = folder_for(cfg.movie_folders, cid, names.get(cid))
            for m in items:
                sid = m.get("stream_id")
                if sid not in movies:
                    m["_folder"] = folder or "Movies"
                    m["_cat"] = cid  # the category list it was found in
                    m["_cats"] = [cid]  # every category it is listed in
                    movies[sid] = m
                else:
                    if folder:  # a category with its own folder wins
                        movies[sid]["_folder"] = folder
                    add_cat(movies[sid], cid)
        catalog["movies"] = list(movies.values())

    if cfg.series_cats:
        catalog["series"] = fetch_series(cfg, xt, old_catalog, catalog["categories"],
                                         catalog["counts"]["series"])
    return catalog


def fetch_series(cfg: Config, xt: Xtream, old_catalog=None, cat_record=None, counts=None):
    """Fetch the selected series categories and each show's episode list.

    Episode lists are the slow part (one API call per show), so they are
    cached in episodes.json as they come in. A show is only re-fetched when
    the provider's last_modified for it changes, and an interrupted run picks
    up where it left off.
    """
    cache_path = os.path.join(cfg.cache_dir, "episodes.json")
    try:
        with open(cache_path) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    # Seed from a catalog written by an older version.
    for s in (old_catalog or {}).get("series", []):
        sid = str(s.get("series_id"))
        if sid not in cache and (s.get("_info") or {}).get("episodes"):
            cache[sid] = {"lm": str(s.get("last_modified")),
                          "episodes": s["_info"]["episodes"]}

    def save():
        tmp = cache_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cache, f)
        os.replace(tmp, cache_path)

    # Gather show lists first (fast), dropping shows listed in several categories.
    shows, seen = [], set()
    available = xt.api("get_series_categories") or []
    names = {str(c["category_id"]): c.get("category_name", "") for c in available}
    if cat_record is not None:
        cat_record["series"] = names
    report_category_changes("series", ((old_catalog or {}).get("categories") or {}).get("series"),
                            names, is_all(cfg.series_cats))
    cats = resolve_categories(cfg.series_cats, available, cfg.series_exclude)
    by_id = {}
    for n, cid in enumerate(cats, 1):
        set_phase("series", names.get(cid, cid), n - 1, len(cats))
        items = xt.api("get_series", category_id=cid) or []
        if counts is not None:
            counts[cid] = len(items)
        log.info("Series category %s (%s): %d shows", cid, names.get(cid, ""), len(items))
        folder = folder_for(cfg.series_folders, cid, names.get(cid))
        for s in items:
            sid = str(s.get("series_id"))
            if sid not in seen:
                seen.add(sid)
                s["_folder"] = folder or "TV"
                s["_cats"] = [cid]
                by_id[sid] = s
                shows.append(s)
            else:
                if folder:  # a category with its own folder wins
                    by_id[sid]["_folder"] = folder
                add_cat(by_id[sid], cid)

    def fresh(s):
        c = cache.get(str(s.get("series_id")))
        return c and c.get("lm") == str(s.get("last_modified"))

    todo = [s for s in shows if not fresh(s)]
    est = len(todo) * (cfg.api_delay + 0.25) / 60
    log.info("Series: %d unique shows, %d cached, %d need episode lists (about %d min)",
             len(shows), len(shows) - len(todo), len(todo), round(est))

    started = last_log = time.time()
    set_phase("episodes", "", 0, len(todo), round(est * 60))
    for i, s in enumerate(todo, 1):
        sid = str(s.get("series_id"))
        try:
            info = xt.api("get_series_info", series_id=sid) or {}
            cache[sid] = {"lm": str(s.get("last_modified")),
                          "episodes": info.get("episodes") or {}}
        except Exception as e:  # keep going on one bad series
            log.warning("Series %s (%s): %s", sid, s.get("name"), e)
        if i % 100 == 0:
            save()
        if i % 10 == 0 or i == len(todo):
            spent = time.time() - started
            set_phase("episodes", s.get("name") or "", i, len(todo),
                      round(spent / i * (len(todo) - i)))
        if time.time() - last_log >= 30 or i == len(todo):
            elapsed = time.time() - started
            left = elapsed / i * (len(todo) - i)
            log.info("Episode lists: %d/%d (%d%%), about %d min left",
                     i, len(todo), i * 100 // len(todo), round(left / 60))
            last_log = time.time()
    if todo:
        save()

    for s in shows:
        c = cache.get(str(s.get("series_id"))) or {}
        s["_info"] = {"episodes": c.get("episodes") or {}}
    return shows


# --------------------------------------------------------------------------
# Movie details (get_vod_info)
# --------------------------------------------------------------------------

# Fields kept from get_vod_info; the rest (and the stream details, which providers
# leave empty) aren't used.
DETAIL_FIELDS = ("movie_image", "backdrop", "genre", "plot", "cast", "director",
                 "releasedate", "duration_secs", "rating", "youtube_trailer", "mpaa")
DETAIL_RETRY = 7 * 86400  # retry a movie whose details failed after a week


def details_key(m):
    """Cache key for a movie's details: its TMDB ID, so copies of the same film in
    several categories share one lookup, or its stream ID when it has none."""
    t = str(tmdb_of(m) or "").strip()
    return f"t{t}" if t.isdigit() and t != "0" else f"s{m.get('stream_id')}"


def trim_details(info):
    if not isinstance(info, dict):
        return {}
    out = {}
    for k in DETAIL_FIELDS:
        v = info.get(k)
        if k == "backdrop" and not v:
            v = info.get("backdrop_path")
        if k == "mpaa" and not v:
            v = info.get("mpaa_rating") or info.get("age")
        if isinstance(v, (list, tuple)):
            v = _first_url(v) if k in ("backdrop", "movie_image") else \
                ", ".join(str(x).strip() for x in v if str(x).strip())
        if v not in (None, "", 0, "0"):
            out[k] = v
    return out


def details_skipped(cfg: Config, catalog):
    """A test for films whose details aren't fetched: those listed only in categories
    named in MOVIE_DETAILS_SKIP (by ID or name, ignoring case)."""
    wanted = {w.strip().lower() for w in cfg.movie_details_skip if w.strip()}
    if not wanted:
        return lambda m: False
    names = (catalog.get("categories") or {}).get("movie", {})
    skip = {str(cid) for cid, name in names.items()
            if str(cid).lower() in wanted or str(name or "").strip().lower() in wanted}
    skip |= {w for w in wanted if w.isdigit()}
    return lambda m: bool(skip) and all(c in skip for c in item_cats(m) or ["?"])


def fetch_movie_details(cfg: Config, catalog, cache, save, workers=2):
    """Fill `cache` with details for every movie in the catalog that hasn't got them.

    One get_vod_info call per film (copies share one), a few at a time. Movie details
    rarely change, so each is fetched once; failures are retried after DETAIL_RETRY.
    `save()` is called as it goes, so an interrupted run picks up where it stopped."""
    import concurrent.futures
    now = time.time()
    todo, keys = {}, set()
    skipped = details_skipped(cfg, catalog)
    held = 0
    for m in catalog.get("movies", []):
        k = details_key(m)
        keys.add(k)
        if skipped(m):
            if k not in todo and k not in cache:
                held += 1
            continue
        c = cache.get(k)
        if k in todo or (c and ("i" in c or now - c.get("t", 0) < DETAIL_RETRY)):
            continue
        todo[k] = m
    # Forget films that are no longer in the catalog.
    for k in [k for k in cache if k not in keys]:
        del cache[k]
    if held:
        log.info("Movie details: skipping %d films in MOVIE_DETAILS_SKIP categories", held)
    if not todo:
        log.info("Movie details: all %d cached", len(keys) - held)
        return
    rate = max(0.05, cfg.api_delay + 0.25) / workers
    log.info("Movie details: %d of %d films need details (about %d min)",
             len(todo), len(keys), round(len(todo) * rate / 60))
    local = threading.local()

    def one(item):
        k, m = item
        if not hasattr(local, "xt"):
            local.xt = Xtream(cfg)
        try:
            d = local.xt.api("get_vod_info", vod_id=m.get("stream_id")) or {}
            return k, m, {"t": int(time.time()), "i": trim_details(d.get("info") if isinstance(d, dict) else None)}
        except Exception as e:
            log.debug("Movie details for %s (%s): %s", m.get("stream_id"), m.get("name"), scrub(e))
            return k, m, {"t": int(time.time()), "err": 1}

    started = last_log = time.time()
    done = failed = streak = 0
    set_phase("details", "", 0, len(todo), round(len(todo) * rate))
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for k, m, entry in pool.map(one, list(todo.items())):
            cache[k] = entry
            done += 1
            if "err" in entry:
                failed += 1
                streak += 1
                if streak >= 50:
                    log.warning("Movie details: 50 failures in a row; stopping for now "
                                "(the rest are tried at the next refresh)")
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
            else:
                streak = 0
            if done % 500 == 0:
                save()
            if done % 10 == 0 or done == len(todo):
                spent = time.time() - started
                set_phase("details", clean_title(m.get("name"), cfg.strip_prefix), done,
                          len(todo), round(spent / done * (len(todo) - done)))
            if time.time() - last_log >= 60 or done == len(todo):
                spent = time.time() - started
                log.info("Movie details: %d/%d (%d%%), about %d min left", done, len(todo),
                         done * 100 // len(todo), round(spent / done * (len(todo) - done) / 60))
                last_log = time.time()
    save()
    log.info("Movie details: %d fetched, %d failed (retried in %d days)",
             done - failed, failed, DETAIL_RETRY // 86400)


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------


LIMIT_REFUSED = (429, 458, 509)  # the provider refusing because the account is at its limit
USAGE_CHECK = 30  # seconds between checks of each account's connections in use
ACCOUNT_FULL_FOR = 60  # after the provider says an account is full, leave it alone this long
IDLE_CLOSE = 60  # seconds without reads before an open file's provider connection is closed
REFUSED_FULL_FOR = 30  # an account that refused what the other one served is left alone this long
MOVED_FOR = 600  # ...and that title keeps using the other account this long
PROXY_RETRY = 120  # an account whose proxy stopped answering goes direct this long
PROXY_SLOW_RETRY = 1800  # ...and one whose proxy delivers too slowly, this long
PROXY_SPEED_WINDOW = 60  # the proxy's speed is judged over this many seconds
PROXY_SPEED_MIN_ACTIVE = 30  # ...of which at least this long spent actually downloading
PROXY_EXIT_TTL = 600  # how often the status page's VPN location is looked up again


class ConnectionPool:
    """Caps simultaneous provider connections, in total and per account, and picks the
    account each new connection uses. Connections in use outside xtreamfs (other apps,
    Emby playing .strm files) are counted from what the provider reports for each account,
    so xtreamfs leaves them room."""

    def __init__(self, limit, cfg=None):
        self._limit = limit
        self.cfg = cfg
        self.cond = threading.Condition()
        self.active = OrderedDict()  # stream -> account, least recently used first
        self.provider_max = {}  # account -> the provider's connection limit
        self.outside = {}  # account -> connections in use outside xtreamfs
        self.full_until = {}  # account -> until when it's left alone
        self.shed_until = {}  # account -> until when no more idle connections are closed for others

    @property
    def limit(self):
        return self._limit if self.cfg is None else self.cfg.max_streams

    @limit.setter
    def limit(self, value):
        self._limit = value
        if self.cfg is not None:
            self.cfg.max_streams = value

    def accounts(self):
        """The accounts xtreamfs streams on, in the order new streams try them."""
        c = self.cfg
        if c is None or not (c.mount_user and c.mount_password) or c.mount_user == c.user:
            return ["main"]
        return ["main", "mount"] if c.account_order == "main" else ["mount", "main"]

    def cap(self, account):
        if self.cfg is None:
            return self.limit
        setting = self.cfg.main_streams if account == "main" else self.cfg.mount_streams
        pmax = self.provider_max.get(account)
        cap = setting or pmax or self.limit
        return min(cap, pmax) if pmax else cap

    def _ours(self, account):
        return sum(1 for a in self.active.values() if a == account)

    def _room(self, account, hard=False):
        """Free connections on an account: under xtreamfs's cap for it, or with `hard`, under
        the provider's own limit (for titles only that account may play)."""
        if time.time() < self.full_until.get(account, 0):
            return 0
        cap = (self.provider_max.get(account) or self.cap(account)) if hard else self.cap(account)
        return cap - self._ours(account) - self.outside.get(account, 0)

    def _pick(self, allowed=None, reserve=0):
        for a in self.accounts():
            if (allowed is None or a in allowed) and self._room(a) > reserve:
                return a
        return None

    def _evict(self, stream, allowed=None):
        """Make room: close the least recently used idle connection; failing that, for a
        player, a pre-fetch, then a scan's read (it reconnects when it can). Playback
        never waits for background work."""
        total_full = len(self.active) >= self.limit
        playing = getattr(stream, "ra", None) is not None
        background = not playing and getattr(stream, "background", False)
        for rank in (0, 1, 2):
            for victim in list(self.active):
                a = self.active[victim]
                if victim is stream or (allowed is not None and a not in allowed):
                    continue
                if rank == 0 and victim.busy:
                    continue
                if rank == 1 and (background or not getattr(victim, "background", False)):
                    continue
                if rank == 2 and (not playing or getattr(victim, "ra", None) is not None
                                  or getattr(victim, "background", False)):
                    continue
                if total_full or self._room(a) + 1 > 0:
                    victim._close_locked_by_pool()
                    self.active.pop(victim, None)
                    if rank:
                        log.debug("Made room for %s: took the connection of %s",
                                  getattr(getattr(stream, "entry", None), "key", "?"),
                                  getattr(getattr(victim, "entry", None), "key", "?"))
                    return True
        return False

    def _swap(self, stream, account):
        """Close one of our connections on `account` that isn't a player's (idle first, then
        pre-fetch, then a scan's read; it reconnects when it can) so `stream` can take its slot."""
        for rank in (0, 1, 2):
            for victim, a in list(self.active.items()):
                if victim is stream or a != account or getattr(victim, "ra", None) is not None:
                    continue
                if rank == 0 and victim.busy:
                    continue
                if rank == 1 and not getattr(victim, "background", False):
                    continue
                victim._close_locked_by_pool()
                self.active.pop(victim, None)
                log.debug("Made room on the %s account for %s: took the connection of %s", account,
                          getattr(getattr(stream, "entry", None), "key", "?"),
                          getattr(getattr(victim, "entry", None), "key", "?"))
                return True
        return False

    def acquire(self, stream, timeout=30, allowed=None):
        with self.cond:
            self.active.pop(stream, None)
            deadline = time.time() + timeout
            while True:
                if len(self.active) < self.limit:
                    a = self._pick(allowed)
                    if a:
                        self.active[stream] = a
                        stream.last_used = time.time()
                        return True
                if self._evict(stream, allowed):
                    continue
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 5))

    def try_acquire(self, stream, reserve=1):
        """Take a connection only if one is free, keeping `reserve` free for
        real reads. Never closes anyone else's connection."""
        with self.cond:
            if len(self.active) < self.limit - reserve:
                a = self._pick(reserve=reserve)
                if a:
                    self.active[stream] = a
                    return True
            return False

    def move(self, stream, account, timeout=10, hard=False, swap=False):
        """Put a stream's connection on another account (when the provider refused the
        first one). With `hard`, the account's own limit applies rather than xtreamfs's cap
        for it (the title can only play there). With `swap` (a player stuck on its account),
        when that account has no room, one of our background or scan connections there is
        closed and its slot handed over: our count on that account stays the same.
        False when there's no room in time."""
        with self.cond:
            if self.active.get(stream) == account:
                return True
            deadline = time.time() + timeout
            while True:
                if account in self.accounts() and self._room(account, hard) > 0:
                    self.active[stream] = account
                    self.cond.notify_all()
                    return True
                if swap and account in self.accounts() and self._swap(stream, account):
                    self.active[stream] = account
                    self.cond.notify_all()
                    return True
                if self._evict(stream, {account}):
                    continue
                left = deadline - time.time()
                if left <= 0:
                    return False
                self.cond.wait(min(left, 5))

    def holds(self, stream):
        with self.cond:
            if stream in self.active:
                self.active.move_to_end(stream)
                stream.last_used = time.time()
                return True
            return False

    def account_of(self, stream):
        with self.cond:
            return self.active.get(stream) or self.accounts()[0]

    def mark_full(self, account, seconds=ACCOUNT_FULL_FOR):
        with self.cond:
            self.full_until[account] = max(self.full_until.get(account, 0), time.time() + seconds)

    def set_usage(self, account, in_use, provider_max):
        """What the provider says is in use on an account; what isn't ours is someone else's.
        When that leaves the account over its limit, idle connections of ours make way."""
        with self.cond:
            if provider_max:
                self.provider_max[account] = provider_max
            if in_use is not None:
                self.outside[account] = max(0, in_use - self._ours(account))
            freed = 0
            # The provider takes a while to notice closed connections, so after making room
            # give it a couple of checks before making more.
            if time.time() >= self.shed_until.get(account, 0):
                while self._room(account) < 0 and self._shed(account):
                    freed += 1
            if freed:
                self.shed_until[account] = time.time() + 2 * USAGE_CHECK
                log.info("Closed %d idle connection%s on the %s account to make room for other apps",
                         freed, "" if freed == 1 else "s", account)
            self.cond.notify_all()

    def _shed(self, account):
        for victim in list(self.active):
            if self.active[victim] == account and not victim.busy:
                victim._close_locked_by_pool()
                self.active.pop(victim, None)
                return True
        return False

    def close_idle(self, seconds=IDLE_CLOSE):
        """Close connections that open files haven't read from for a while, so they're
        free for other apps; the file reconnects when it's read again."""
        now = time.time()
        with self.cond:
            for victim in list(self.active):
                if not victim.busy and now - getattr(victim, "last_used", now) > seconds:
                    victim._close_locked_by_pool()
                    self.active.pop(victim, None)
            self.cond.notify_all()

    def view(self):
        with self.cond:
            return {"limit": self.limit, "in_use": len(self.active),
                    "accounts": [{"account": a, "cap": self.cap(a), "ours": self._ours(a),
                                  "outside": self.outside.get(a, 0),
                                  "provider_max": self.provider_max.get(a),
                                  "full": time.time() < self.full_until.get(a, 0)}
                                 for a in self.accounts()]}

    def touch(self, stream):
        stream.last_used = time.time()
        with self.cond:
            if stream in self.active:
                self.active.move_to_end(stream)

    def release(self, stream):
        with self.cond:
            self.active.pop(stream, None)
            self.cond.notify_all()


NS = 1_000_000_000
SKIP_FORWARD = 4 * 1024 * 1024  # read through small forward gaps instead of reconnecting
STREAM_TIMEOUT = (15, 8)  # connect, and longest wait for the next bytes before reconnecting
RECONNECT_DELAYS = (1, 2, 4, 8, 15)
STALL_HEAD = 16 * 2**20  # only a file that sends nothing at its start is taken as broken
STALL_FOR = 6 * 3600  # a file the provider sends nothing for is failed at once for this long
RA_CHUNK = 256 * 1024
RA_KEEP_BEHIND = 2 * 1024 * 1024  # kept behind the player, for slightly out-of-order reads
RA_IDLE = 30  # seconds paused with a full buffer before the connection is let go
RA_WAIT = 60  # longest a read waits for the read-ahead to bring its bytes
RA_DISK_KEEP_BEHIND = 64 * 2**20  # on disk, kept behind the player for rewinds
RA_DISK_MIN_FREE = 10 * 2**30  # leave at least this much free on the disk
QUICK_STALL_BELOW = 64 * 2**20  # a quick stall switch only while less than this is buffered ahead
QUICK_SWITCHES = 2  # quick switches in a row before waiting the usual time again
READ_PIECE = 256 * 1024  # largest single read from a provider connection
COPY_MBPS = 40  # a reader taking more than this (MB/s, sustained) is copying, not playing
COPY_JUDGE_SECONDS = 15  # ...judged over this long
PLAYER_ACTIVE = 10  # a player that read within this many seconds counts as playing
READ_AHEADS = weakref.WeakSet()  # every read-ahead running now


def players_active(exclude=None):
    """Whether anything is playing (a read-ahead that isn't a copy, read from lately)."""
    now = time.time()
    for ra in list(READ_AHEADS):
        if ra is exclude or ra.is_copy or ra.stopped:
            continue
        if now - ra.last_read < PLAYER_ACTIVE and ra.taken:
            return True
    return False


class RingFile:
    """A file's bytes [start, end) kept in a fixed-size file on disk, written round and
    round (position p lives at p % capacity). The caller keeps end - start <= capacity."""

    def __init__(self, path, capacity):
        self.path, self.cap = path, capacity
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        self.lock = threading.Lock()

    def write(self, pos, b):
        i, mv = pos % self.cap, memoryview(b)
        first = min(len(b), self.cap - i)
        os.pwrite(self.fd, mv[:first], i)
        if first < len(b):
            os.pwrite(self.fd, mv[first:], 0)

    def read(self, pos, n):
        i = pos % self.cap
        first = min(n, self.cap - i)
        data = os.pread(self.fd, first, i)
        if first < n:
            data += os.pread(self.fd, n - first, 0)
        return data

    def close(self):
        with self.lock:
            fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(self.path)
            except OSError:
                pass


def ring_file(cfg, key, nbytes):
    """A RingFile for a disk read-ahead, or None (off, or not enough free space)."""
    d = os.path.join(cfg.cache_dir, "readahead")
    try:
        os.makedirs(d, exist_ok=True)
        if shutil.disk_usage(d).free < nbytes + RA_DISK_MIN_FREE:
            log.info("Not enough free disk space for a %.0f MB read-ahead of %s; using memory",
                     nbytes / 2**20, key)
            return None
        return RingFile(os.path.join(d, f"{key}-{uuid.uuid4().hex[:8]}.buf"), nbytes)
    except Exception as e:
        log.warning("Couldn't start a disk read-ahead for %s: %s", key, e)
        return None


def clear_read_ahead_dir(cfg):
    """Remove disk read-ahead files left by an earlier run."""
    d = os.path.join(cfg.cache_dir, "readahead")
    try:
        for n in os.listdir(d):
            if n.endswith(".buf"):
                os.unlink(os.path.join(d, n))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("Couldn't clear %s: %s", d, e)


class StallWatch:
    """Closes a provider response when one read from it has waited too long, so the
    reader gives up on it at once (one thread for all of them)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reads = {}  # token -> (deadline, response)
        self.fired = set()
        self.thread = None

    def begin(self, token, seconds, resp):
        if not seconds or resp is None:
            return
        with self.lock:
            self.reads[token] = (time.time() + seconds, resp)
            self.fired.discard(token)
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True, name="stall-watch")
                self.thread.start()

    def end(self, token):
        """Whether the watch closed the response."""
        with self.lock:
            self.reads.pop(token, None)
            if token in self.fired:
                self.fired.discard(token)
                return True
            return False

    def _run(self):
        while True:
            time.sleep(0.25)
            now, late = time.time(), []
            with self.lock:
                for token, (deadline, resp) in list(self.reads.items()):
                    if now >= deadline:
                        del self.reads[token]
                        self.fired.add(token)
                        late.append(resp)
            for resp in late:
                try:
                    resp.close()
                except Exception:
                    pass


STALL_WATCH = StallWatch()


def proxy_down(fs, proxy):
    f = getattr(fs, "proxy_is_down", None)
    return bool(f and f(proxy))


def proxy_read(fs, proxy, nbytes, seconds):
    f = getattr(fs, "proxy_read", None)
    if f:
        f(proxy, nbytes, seconds)


class Stats:
    """Per-interval counters for provider traffic, logged periodically."""

    def __init__(self):
        self.lock = threading.Lock()
        self._reset()

    def _reset(self):
        self.requests = self.redirects = self.cache_hits = self.errors = 0
        self.prefetched = self.resized = 0
        self.mem_reads = 0
        self.reconnects = 0
        self.stalled = self.stall_skips = 0
        self.hidden = 0
        self.unavailable = 0
        self.fallbacks = set()  # titles moved to the other account after a refusal
        self.refused_by = collections.Counter()  # account -> refused requests
        self.error_kinds = collections.Counter()
        self.bytes = 0
        self.ttfb = []
        self.files = set()

    def request(self, key, seconds, redirected, cache_hit, status, account=None):
        with self.lock:
            self.requests += 1
            self.files.add(key)
            self.ttfb.append(seconds)
            self.redirects += redirected
            self.cache_hits += cache_hit
            if status in UNAVAILABLE:
                self.unavailable += 1
                if account:
                    self.refused_by[account] += 1
            elif status not in (200, 206):
                self.errors += 1
                self.error_kinds[f"HTTP {status}"] += 1

    def error(self, key, kind="connection error"):
        with self.lock:
            self.requests += 1
            self.files.add(key)
            self.errors += 1
            self.error_kinds[kind] += 1

    def prefetch(self, resized=False):
        with self.lock:
            self.prefetched += 1
            self.resized += resized

    def size_fixed(self):
        with self.lock:
            self.resized += 1

    def stall(self, skipped=False):
        with self.lock:
            if skipped:
                self.stall_skips += 1
            else:
                self.stalled += 1

    def mem_read(self):
        with self.lock:
            self.mem_reads += 1

    def reconnect(self):
        with self.lock:
            self.reconnects += 1

    def add_bytes(self, n):
        with self.lock:
            self.bytes += n

    def report(self, interval):
        with self.lock:
            if not self.requests and not self.mem_reads and not self.prefetched \
                    and not self.stall_skips:
                return None
            t = sorted(self.ttfb) or [0]
            msg = ("Provider, last %ds: %d requests for %d files | first byte avg %.2fs, "
                   "p90 %.2fs | %d redirects followed, %d redirect-cache hits | "
                   "%.0f MB read | %d errors | %d unavailable at provider | "
                   "%d reads served from memory") % (
                interval, self.requests, len(self.files), sum(t) / len(t),
                t[int(len(t) * 0.9) if len(t) > 1 else 0], self.redirects,
                self.cache_hits, self.bytes / 2**20, self.errors, self.unavailable,
                self.mem_reads)
            if self.reconnects:
                msg += " | %d dropped connections picked up again" % self.reconnects
            if self.prefetched:
                msg += " | %d files pre-fetched" % self.prefetched
            if self.resized:
                msg += " | %d file sizes corrected" % self.resized
            if self.stalled:
                msg += " | %d files the provider sends nothing for" % self.stalled
            if self.hidden:
                msg += " | %d titles every account refuses hidden" % self.hidden
            if self.stall_skips:
                msg += " | %d opens of those failed at once" % self.stall_skips
            if len(self.refused_by) > 1 or self.fallbacks:
                names = {"main": "main account", "mount": "second account"}
                msg += " (" + ", ".join(f"{v} on the {names.get(k, k)}"
                                        for k, v in self.refused_by.most_common()) + ")"
            if self.fallbacks:
                msg += (" | %d files refused on one account and served by the other"
                        % len(self.fallbacks))
            if self.error_kinds:
                msg += " (" + ", ".join(f"{k} x{v}" for k, v in
                                       self.error_kinds.most_common(4)) + ")"
            self._reset()
            return msg


BLOCK = 128 * 1024
UNAVAILABLE = (403, 404, 410)  # the provider refuses this particular title


TOUCH_FOR = 365 * 86400  # how long a folder marked as modified stays so (going back would look like a change too)


class Refused(Exception):
    """The provider refused a title (one of UNAVAILABLE): reconnecting won't help."""

    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


class EdgeCache:
    """Keeps the first and last few MB of recently read files in memory.

    While analysing a file, Plex reads its header and its end (where MKV and
    MP4 keep their index) several times, often from separate opens. Serving
    those repeats from memory saves a provider request for each one. Only the
    edges of files are cached, so playback through the middle of a title
    doesn't push them out.
    """

    def __init__(self, max_bytes, edge_bytes):
        self.max_bytes = max_bytes
        self.edge = edge_bytes
        self.blocks = OrderedDict()  # (key, block index) -> bytes
        self.used = 0
        self.lock = threading.Lock()

    def enabled(self):
        return self.max_bytes > 0 and self.edge > 0

    def in_edge(self, offset, size, file_size):
        return offset < self.edge or offset + size > file_size - self.edge

    def get(self, key, offset, size, file_size):
        if not self.enabled():
            return None
        end = min(offset + size, file_size)
        first, last = offset // BLOCK, (end - 1) // BLOCK
        with self.lock:
            parts = []
            for i in range(first, last + 1):
                b = self.blocks.get((key, i))
                if b is None:
                    return None
                self.blocks.move_to_end((key, i))
                parts.append(b)
        data = b"".join(parts)
        start = offset - first * BLOCK
        return data[start:start + (end - offset)]

    def has(self, key, offset):
        with self.lock:
            return (key, offset // BLOCK) in self.blocks

    def drop(self, key):
        """Forget a file's blocks (its size changed, so its end moved)."""
        with self.lock:
            for k in [k for k in self.blocks if k[0] == key]:
                self.used -= len(self.blocks.pop(k))

    def put(self, key, offset, data, file_size):
        """Store the whole blocks contained in data (which starts at offset)."""
        if not self.enabled() or offset % BLOCK:
            return
        with self.lock:
            for pos in range(0, len(data), BLOCK):
                chunk = data[pos:pos + BLOCK]
                start = offset + pos
                if len(chunk) < BLOCK and start + len(chunk) < file_size:
                    break  # incomplete block that isn't the end of the file
                if not self.in_edge(start, len(chunk), file_size):
                    continue
                k = (key, start // BLOCK)
                if k in self.blocks:
                    self.blocks.move_to_end(k)
                    continue
                self.blocks[k] = chunk
                self.used += len(chunk)
            while self.used > self.max_bytes and self.blocks:
                _, old = self.blocks.popitem(last=False)
                self.used -= len(old)


class SizeChanged(Exception):
    """The provider answered 416: the saved file size is larger than the file."""
    def __init__(self, size):
        super().__init__(f"file is now {size} bytes" if size else "file size changed")
        self.size = size


def range_total(r):
    """The full file size from a Content-Range header (206 or 416), or 0."""
    m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range", ""))
    return int(m.group(1)) if m else 0


def read_n(r, n):
    chunks, got = [], 0
    while got < n:
        b = r.raw.read(n - got)
        if not b:
            break
        chunks.append(b)
        got += len(b)
    return b"".join(chunks)


class Stream:
    def __init__(self, fs, entry, size):
        self.fs = fs
        self.entry = entry
        self.size = size
        self.resp = None
        self.pos = 0
        self.resp_pos = -1  # where the current provider response started
        self.got_any = False  # whether the provider has sent this file anything yet
        self.lock = threading.Lock()
        self._busy = False
        self.ra = None  # ReadAhead while the file is playing
        self.seq_end, self.seq_bytes = -1, 0  # how far the file has been read straight through
        # Bytes read since the last block boundary, collected for the edge cache.
        self.acc_pos = None
        self.acc = b""
        self.nxt = -1

    @property
    def busy(self):
        # A read-ahead that's still going holds its connection; the pool mustn't take it.
        ra = self.ra
        return self._busy or (ra is not None and not ra.done)

    @busy.setter
    def busy(self, value):
        self._busy = value

    def _connect(self, pos):
        """A new provider connection from `pos` on (this stream's pool slot is kept)."""
        r = self.fs.fetch(self.entry, f"bytes={pos}-", STREAM_TIMEOUT, self)
        if r.status_code == 416:
            total = range_total(r)
            r.close()
            raise SizeChanged(total)
        if r.status_code != 206:
            r.close()
            raise Refused(r.status_code) if r.status_code in UNAVAILABLE else \
                OSError(EIO, f"HTTP {r.status_code} on reconnect")
        return r

    def _stop_read_ahead(self):
        ra, self.ra = self.ra, None
        if ra is not None:
            ra.halt()
        self.seq_bytes = 0

    def _close_locked_by_pool(self):
        r, self.resp = self.resp, None
        if r is not None:
            try:
                r.close()
            except Exception:
                pass

    def _open(self, offset):
        self._close_locked_by_pool()
        # A file that jumps (a player reading the header, then the index at the end, then
        # the start) keeps its slot while it reconnects: giving it back would let a scan take
        # it and leave the player waiting at every jump.
        if not self.fs.pool.holds(self) and not self.fs.pool.acquire(self):
            raise OSError(EIO, "provider connection limit reached")
        # Near either end of the file, start at a block boundary so the
        # whole block can go in the edge cache (costs under 128 KB extra).
        start = offset
        if self.fs.cache.enabled() and self.fs.cache.in_edge(offset, 1, self.size):
            start = offset - offset % BLOCK
        try:
            r = self.fs.fetch(self.entry, f"bytes={start}-", STREAM_TIMEOUT, self)
        except Exception:
            self.fs.pool.release(self)
            raise
        if r.status_code == 200:
            start = 0  # server ignored the range; the body starts at byte 0
        elif r.status_code == 416:
            total = range_total(r)
            r.close()
            self.fs.pool.release(self)
            raise SizeChanged(total)
        elif r.status_code != 206:
            r.close()
            self.fs.pool.release(self)
            raise OSError(EIO, f"HTTP {r.status_code}")
        if r.status_code == 206:
            total = range_total(r)
            if total and total != self.size:
                # The provider replaced the file: the size it reports now is the real one.
                self.fs.set_size(self.entry, total, self.size)
                self.size = total
        self.resp = r
        self.resp_pos = self.pos = start
        self.acc_pos = None
        if start < offset and start < self.size:
            self._read_exact(offset - start)  # read forward, filling the cache

    def read(self, size, offset):
        if offset >= self.size:
            return b""
        size = min(size, self.size - offset)
        with self.lock:
            self.busy = True
            try:
                if self.ra is not None:
                    data = self.ra.take(offset, size)
                    if data is not None:
                        self.fs.pool.touch(self)
                        self.got_any = self.got_any or bool(data)
                        return data
                    # The player jumped outside the buffer (or it ran dry): carry on
                    # with an ordinary connection from where it asked.
                    self._stop_read_ahead()
                if self.resp is not None and offset < self.pos:
                    # The kernel sometimes sends reads slightly out of order.
                    # If the stream already passed this range, it may be in
                    # the edge cache; that avoids reconnecting to go back.
                    cached = self.fs.cache.get(self.entry.key, offset, size, self.size)
                    if cached is not None and len(cached) == size:
                        self.fs.stats.mem_read()
                        return cached
                if self.resp is None or offset < self.pos or \
                        offset - self.pos > SKIP_FORWARD:
                    try:
                        self._open(offset)
                    except SizeChanged as e:
                        # The saved size is out of date (the provider replaced the
                        # file). Learn the real one; reads past it are end-of-file.
                        new = e.size or self.fs.reprobe_size(self.entry)
                        if not new:
                            raise OSError(EIO, "HTTP 416")
                        if new != self.size:
                            self.fs.set_size(self.entry, new, self.size)
                            self.size = new
                        if offset >= self.size:
                            return b""
                        size = min(size, self.size - offset)
                        self._open(offset)
                    if offset >= self.size:
                        return b""  # the file turned out shorter than its saved size
                    size = min(size, self.size - offset)
                elif offset > self.pos:
                    self._read_exact(offset - self.pos)
                data = self._read_exact(size)
                self.fs.pool.touch(self)
                self._maybe_read_ahead(offset, len(data))
                return data
            except OSError:
                raise
            except Exception as e:
                log.warning("Read error on %s at %d: %s", self.entry.key, offset, e)
                self._close_locked_by_pool()
                self.fs.pool.release(self)
                raise OSError(EIO, str(e))
            finally:
                self.busy = False

    def _maybe_read_ahead(self, offset, n):
        """Start reading ahead once the file is being played (read straight through)."""
        if offset == self.seq_end:
            self.seq_bytes += n
        else:
            self.seq_bytes = n
        self.seq_end = offset + n
        cfg = self.fs.cfg
        limit = int(cfg.read_ahead_mb * 2**20)
        if (limit and self.resp is not None and self.pos == self.seq_end < self.size
                and self.seq_bytes >= cfg.read_ahead_start_mb * 2**20):
            ring = None
            disk = int(cfg.read_ahead_disk_mb * 2**20)
            if disk > limit:
                # Minutes ahead, on disk; the ring also holds what's kept behind the player.
                ring = ring_file(cfg, self.entry.key, disk + RA_DISK_KEEP_BEHIND + RA_CHUNK)
                if ring is not None:
                    limit = disk
            resp, self.resp = self.resp, None
            self.ra = ReadAhead(self, resp, self.pos, limit, ring)

    def _read_exact(self, n):
        chunks, got, tries, blank = [], 0, 0, 0
        quick_left = QUICK_SWITCHES
        token = object()
        while got < n:
            err = None
            # A reader waits on this, so a silent connection is given up on quickly.
            resp = self.resp
            px = getattr(resp, "xt_proxy", "") if resp is not None else ""
            if px and proxy_down(self.fs, px):
                # The proxy was set aside: drop this connection and reconnect (direct).
                try:
                    resp.close()
                except Exception:
                    pass
                self.resp = None
                at = self.pos + got
                try:
                    r = self._connect(at)
                except Exception as e:  # the usual reconnect below sorts it out
                    log.debug("Moving %s off the proxy at %d failed: %s", self.entry.key, at, e)
                    continue
                self.resp, self.resp_pos = r, at
                continue
            STALL_WATCH.begin(token, self.fs.cfg.quick_stall if quick_left else 0, resp)
            try:
                b = resp.raw.read(min(n - got, READ_PIECE)) if resp is not None else b""
            except Exception as e:
                b, err = b"", e
            fired = STALL_WATCH.end(token)
            # (A proxy's speed is judged from playback's read-ahead only: these reads are
            # short ones from scans and file starts, which mostly wait for the provider.)
            if not b:
                at = self.pos + got
                if self.resp is not None and at < self.size:
                    try:
                        self.resp.close()  # it's broken; don't read from it again
                    except Exception:
                        pass
                    self.resp = None
                    if at == self.resp_pos and not fired:
                        blank += 1  # the provider answered but sent nothing at all
                if at >= self.size:
                    break
                if blank >= 2 and not self.got_any and at < STALL_HEAD:
                    # Twice no data at the start of a file that has never sent a byte
                    # (the second time on the other account, if there is one): it's
                    # broken at the provider. Fail it now, and fail it at once for a
                    # while instead of making every scan wait. A file that has played,
                    # or a read further in (resuming after a pause), is never failed
                    # like this: the provider is only slow, so keep trying.
                    self.fs.mark_stalled(self.entry)
                    raise OSError(EIO, "provider sends nothing for this file")
                if fired:
                    # Silent too long: straight to the other account, without waiting or
                    # counting it as a failure (a few times in a row at most).
                    quick_left -= 1
                    self.fs.avoid_account(self.entry, self)
                else:
                    if tries >= self.fs.cfg.reconnect_tries:
                        raise err or OSError(EIO, "provider connection lost")
                    if blank or tries >= 1:
                        self.fs.avoid_account(self.entry, self)  # try the other account next
                    # The connection dropped (or stalled) before the end: pick up where it stopped.
                    time.sleep(RECONNECT_DELAYS[min(tries, len(RECONNECT_DELAYS) - 1)])
                    tries += 1
                try:
                    r = self._connect(at)
                except SizeChanged as e:
                    # The provider replaced the file with a shorter one: it ends here.
                    new = e.size or self.fs.reprobe_size(self.entry)
                    if not new:
                        raise OSError(EIO, "HTTP 416")
                    if new != self.size:
                        self.fs.set_size(self.entry, new, self.size)
                        self.size = new
                    if at >= self.size:
                        break
                    continue
                except Refused as e:
                    raise OSError(EIO, f"HTTP {e.status} on reconnect")  # no point trying again
                except Exception as e:
                    log.debug("Reconnect %d for %s at %d failed: %s", tries, self.entry.key, at, e)
                    continue
                total = range_total(r)
                if total and total != self.size:
                    self.fs.set_size(self.entry, total, self.size)
                    self.size = total
                self.resp = r
                self.resp_pos = at
                self.fs.stats.reconnect()
                log.info("Provider connection for %s %s at %.0f MB; picked up again (%s account)",
                         self.entry.key, "went silent" if fired else "dropped", at / 2**20,
                         self.fs.pool.account_of(self))
                continue
            chunks.append(b)
            got += len(b)
            self.got_any = True
            quick_left = QUICK_SWITCHES
        data = b"".join(chunks)
        self._feed(self.pos, data)
        self.pos += got
        self.fs.stats.add_bytes(got)
        return data

    def _feed(self, p, b):
        """Collect sequentially read bytes into whole blocks for the edge cache."""
        cache = self.fs.cache
        if not cache.enabled() or not b:
            return
        if self.acc_pos is None or p != self.nxt:
            self.acc_pos = p + (-p) % BLOCK  # next block boundary
            self.acc = b""
        want = self.acc_pos + len(self.acc)
        if p <= want < p + len(b):
            self.acc += b[want - p:]
        self.nxt = p + len(b)
        n = len(self.acc) // BLOCK * BLOCK
        if self.acc_pos + len(self.acc) >= self.size:
            n = len(self.acc)  # the file's last, shorter block
        if n:
            cache.put(self.entry.key, self.acc_pos, self.acc[:n], self.size)
            self.acc_pos += n
            self.acc = self.acc[n:]


    def close(self):
        with self.lock:
            self._stop_read_ahead()
            self._close_locked_by_pool()
        self.fs.pool.release(self)


class ReadAhead:
    """Keeps reading a playing file ahead of the player, on the stream's own provider
    connection, and reconnects by itself when that connection drops or stalls, so the
    player reads from the buffer meanwhile. The buffer is in memory, or (`ring`) a file on
    disk holding minutes of the file. It lets the connection go when the player has
    paused with a full buffer, or at the end of the file."""

    def __init__(self, stream, resp, pos, limit, ring=None):
        self.s = stream
        self.resp = resp
        self.start = pos  # file offset of the first byte held
        self._end = pos  # file offset just past the last byte held
        self.buf = bytearray()  # the bytes, when held in memory
        self.ring = ring  # or a RingFile on disk
        self.keep_behind = RA_DISK_KEEP_BEHIND if ring is not None else RA_KEEP_BEHIND
        self.cpos = pos  # where the player has read up to
        self.limit = limit
        self.cond = threading.Condition()
        self.stopped = False
        self.done = False  # the thread has finished (and let go of its connection)
        self.failed = None
        self.paused = False  # the thread let its connection go while the player paused
        self.resume_pending = False
        self.last_read = time.time()
        # Copy or player: judged from how fast the reader takes data.
        self.is_copy = False
        self.taken = 0  # bytes the reader has taken
        self.judge = [time.time(), 0]  # [window start, bytes taken in it]
        self.held = False  # its download is being held back for a player
        self.pace = [0.0, 0]  # [window start, bytes] for holding it back
        READ_AHEADS.add(self)
        threading.Thread(target=self._run, daemon=True, name="read-ahead").start()

    @property
    def end(self):
        return self._end

    def _resume(self):
        """The player carried on after a pause: start reading ahead again (under self.cond)."""
        self.paused = self.done = False
        self.resume_pending = True
        self.resp = None
        threading.Thread(target=self._run, daemon=True, name="read-ahead").start()

    def ahead(self):
        return self._end - self.cpos

    def _drop_before(self, off):
        """Forget what's before `off` (under self.cond)."""
        if off <= self.start:
            return
        off = min(off, self._end)
        if self.ring is None:
            del self.buf[:off - self.start]
        self.start = off

    def take(self, offset, size):
        """The bytes at `offset`, waiting for them if they're on their way. None when
        they're outside what this read-ahead holds or will soon bring."""
        size = min(size, self.s.size - offset)
        want = offset + size
        deadline = time.time() + RA_WAIT
        with self.cond:
            if offset < self.start or offset > self._end + SKIP_FORWARD:
                return None
            self.cpos = max(self.cpos, offset)
            self.last_read = time.time()
            if self.paused and not self.stopped and self._end < self.s.size:
                self._resume()
            self.cond.notify_all()
            while self._end < want and not self.done:
                left = deadline - time.time()
                if left <= 0:
                    break
                self.cond.wait(left)
            if self._end < want or offset < self.start:
                return None
            if self.ring is not None:
                try:
                    data = self.ring.read(offset, size)
                except Exception as e:
                    log.warning("Disk read-ahead for %s couldn't be read: %s", self.s.entry.key, e)
                    return None
            else:
                i = offset - self.start
                data = bytes(self.buf[i:i + size])
            self.cpos = max(self.cpos, want)
            self._drop_before(self.cpos - self.keep_behind)
            self.cond.notify_all()
            self._judge(len(data))
        self.s.fs.stats.mem_read()
        return data

    def _judge(self, n):
        """Count bytes the reader took; every so often decide whether it's copying."""
        self.taken += n
        now = time.time()
        self.judge[1] += n
        span = now - self.judge[0]
        if span < COPY_JUDGE_SECONDS:
            return
        rate = self.judge[1] / span / 2**20
        self.judge = [now, 0]
        # A copy being held back can only read as fast as it's let through: it stays a copy
        # while it keeps up with that.
        limit = getattr(self.s.fs.cfg, "copy_limit_mbps", 0)
        threshold = 0.6 * limit if (self.held and limit) else COPY_MBPS
        was, self.is_copy = self.is_copy, rate > threshold
        if self.is_copy != was:
            log.info("%s is being %s (%.0f MB/s)", self.s.entry.key,
                     "copied" if self.is_copy else "played again", rate)

    def _hold_back(self, n):
        """For a copy while something plays: wait so its download stays under the limit."""
        limit = getattr(self.s.fs.cfg, "copy_limit_mbps", 0)
        hold = bool(limit) and self.is_copy and players_active(exclude=self)
        if hold != self.held:
            self.held = hold
            log.info("%s: copy %s while something plays", self.s.entry.key,
                     f"held to {limit:g} MB/s" if hold else "back to full speed")
            self.pace = [time.time(), 0]
        if not hold:
            return
        now = time.time()
        if now - self.pace[0] > 2:
            self.pace = [now, 0]
        self.pace[1] += n
        wait = self.pace[1] / (limit * 2**20) - (now - self.pace[0])
        if wait > 0:
            with self.cond:
                if not self.stopped:
                    self.cond.wait(min(wait, 1.0))

    def halt(self):
        READ_AHEADS.discard(self)
        with self.cond:
            self.stopped = True
            r = self.resp
            done = self.done
            self.cond.notify_all()
        if r is not None:
            try:
                r.close()  # wakes the thread if it's waiting on the provider
            except Exception:
                pass
        if done and self.ring is not None:
            self.ring.close()  # otherwise the thread removes it as it finishes

    def _store(self, pos, b):
        """Add bytes read at `pos` (== self._end)."""
        with self.cond:
            if self.stopped:
                return
            if self.ring is not None:
                # Never let the end run over the start in the ring.
                self._drop_before(pos + len(b) - self.ring.cap)
                self.ring.write(pos, b)
            else:
                self.buf += b
            self._end = pos + len(b)
            self.cond.notify_all()

    def _run(self):
        s, tries = self.s, 0
        last_drop = -1
        quick_left = QUICK_SWITCHES
        token = object()
        try:
            while True:
                with self.cond:
                    while not self.stopped and self._end - self.cpos >= self.limit:
                        if time.time() - self.last_read > RA_IDLE:
                            self.paused = True
                            return  # paused: let the connection go, keep the buffer
                        self.cond.wait(1)
                    if self.stopped:
                        return
                    pos = self._end
                    ahead = self._end - self.cpos
                if pos >= s.size:
                    return
                err = None
                resp = self.resp
                px = getattr(resp, "xt_proxy", "") if resp is not None else ""
                rerouting = bool(px) and proxy_down(s.fs, px)
                quick = s.fs.cfg.quick_stall if (quick_left and ahead < QUICK_STALL_BELOW) else 0
                t_read = time.time()
                if rerouting:
                    b = b""  # the proxy was set aside: reconnect (direct) at once
                else:
                    STALL_WATCH.begin(token, quick, resp)
                    try:
                        b = resp.raw.read(min(RA_CHUNK, s.size - pos)) if resp is not None else b""
                    except Exception as e:
                        b, err = b"", e
                fired = False if rerouting else STALL_WATCH.end(token)
                if px and not rerouting:
                    proxy_read(s.fs, px, len(b), time.time() - t_read)
                if self.stopped:
                    return
                if not b:
                    with self.cond:
                        old, self.resp = self.resp, None
                    if old is not None:
                        try:
                            old.close()  # it's broken; don't read from it again
                        except Exception:
                            pass
                    resuming = self.resume_pending
                    self.resume_pending = False
                    if rerouting:
                        delay = 0
                    elif resuming:
                        # Carrying on after a pause: get a connection back first.
                        if not s.fs.pool.holds(s) and not s.fs.pool.acquire(s, timeout=30):
                            self.failed = "no free provider connection after the pause"
                            return
                        delay = 0
                    elif fired:
                        # Silent too long while the player needs data: straight to the
                        # other account, without waiting or counting it as a failure.
                        quick_left -= 1
                        s.fs.avoid_account(s.entry, s)
                        delay = 0
                    else:
                        if tries >= s.fs.cfg.reconnect_tries:
                            self.failed = err or "connection closed early"
                            log.warning("Provider connection for %s dropped at %.0f MB and couldn't "
                                        "be picked up again: %s", s.entry.key, pos / 2**20,
                                        scrub(self.failed))
                            return
                        if pos == last_drop:
                            # Stuck at the same spot again: the provider is slow on this
                            # account; the other account often isn't.
                            s.fs.avoid_account(s.entry, s)
                        delay = RECONNECT_DELAYS[min(tries, len(RECONNECT_DELAYS) - 1)]
                        tries += 1
                    last_drop = pos
                    if delay:
                        time.sleep(delay)
                    if self.stopped:
                        return
                    try:
                        r = s._connect(pos)
                    except SizeChanged as e:
                        if e.size and e.size != s.size:
                            s.fs.set_size(s.entry, e.size, s.size)
                            s.size = e.size
                        return  # the file ends here (reads past it are end-of-file)
                    except Refused as e:
                        self.failed = f"HTTP {e.status}"
                        return
                    except Exception as e:
                        if fired:
                            tries += 1  # a failed reconnect counts as usual
                        log.debug("Reconnect %d for %s at %d failed: %s", tries, s.entry.key, pos, e)
                        continue
                    with self.cond:
                        if self.stopped:
                            r.close()
                            return
                        self.resp = r
                    s.fs.stats.reconnect()
                    if resuming or rerouting:
                        log.debug("Reading ahead of %s again (%s), from %.0f MB", s.entry.key,
                                  "off the proxy" if rerouting else "after a pause", pos / 2**20)
                    else:
                        log.info("Provider connection for %s %s at %.0f MB; picked up again "
                                 "(%s account; the player read from the buffer meanwhile)",
                                 s.entry.key, f"silent {quick:g}s" if fired else "dropped",
                                 pos / 2**20, s.fs.pool.account_of(s))
                    continue
                tries = 0
                quick_left = QUICK_SWITCHES
                s.fs.stats.add_bytes(len(b))
                s._feed(pos, b)
                self._store(pos, b)
                self._hold_back(len(b))
        except Exception as e:
            self.failed = e
            if not self.stopped:
                log.warning("Read-ahead for %s stopped: %s", s.entry.key, scrub(e))
        finally:
            STALL_WATCH.end(token)
            with self.cond:
                r, self.resp = self.resp, None
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
            if not self.stopped:
                s.fs.pool.release(s)  # when halted, the stream sorts out its own slot
            with self.cond:
                self.done = True
                stopped = self.stopped
                self.cond.notify_all()
            if stopped:
                READ_AHEADS.discard(self)
            if stopped and self.ring is not None:
                self.ring.close()


class Prefetcher:
    """Fetches the start and end of the next few files in a show in the background.

    Plex's media analysis opens a show's episodes one after another and, for
    each one, reads its header and then its end (where MKV and MP4 keep their
    index). Each of those is a fresh provider connection with its redirect, so
    it takes a couple of seconds per file. When a file is opened, the next few
    files in the same folder (then the following season folders) are fetched
    ahead into the edge cache, using only connections nobody else needs, so the
    analysis finds them in memory. The fetch also checks each file's size.
    """

    def __init__(self, fs, ahead, head_mb, tail_mb):
        self.fs = fs
        self.ahead = ahead
        edge = fs.cache.edge
        self.head = min(edge, int(head_mb * 2**20)) // BLOCK * BLOCK
        self.tail = min(edge, int(tail_mb * 2**20))
        self.queue = deque()
        self.queued = set()
        self.cond = threading.Condition()
        self.sorted = OrderedDict()  # (id(tree), folder) -> sorted names
        workers = max(1, min(getattr(fs.cfg, "prefetch_workers", 2), fs.cfg.max_streams - 1))
        for _ in range(workers):
            threading.Thread(target=self._worker, daemon=True).start()
        log.info("Pre-fetch on: %d files ahead, first %.1f MB and last %.1f MB of each "
                 "(%d worker%s)", ahead, self.head / 2**20, self.tail / 2**20,
                 workers, "" if workers == 1 else "s")

    def _names(self, tree, folder):
        k = (id(tree), folder)
        names = self.sorted.get(k)
        if names is None:
            names = sorted(tree.dirs.get(folder, ()))
            self.sorted[k] = names
            while len(self.sorted) > 64:
                self.sorted.popitem(last=False)
        return names

    def _files_after(self, tree, folder, after, out):
        names = self._names(tree, folder)
        base = "" if folder == "/" else folder
        for n in names[bisect.bisect_right(names, after) if after else 0:]:
            p = f"{base}/{n}"
            if p in tree.files:
                out.append(p)
                if len(out) >= self.ahead:
                    return

    def next_files(self, path):
        tree = self.fs.tree
        folder, name = path.rsplit("/", 1)
        folder = folder or "/"
        out = []
        self._files_after(tree, folder, name, out)
        if len(out) < self.ahead and folder != "/":
            # Carry on into the next season folders of the same show.
            parent, me = folder.rsplit("/", 1)
            parent = parent or "/"
            names = self._names(tree, parent)
            base = "" if parent == "/" else parent
            for n in names[bisect.bisect_right(names, me):]:
                d = f"{base}/{n}"
                if d in tree.dirs:
                    self._files_after(tree, d, None, out)
                    if len(out) >= self.ahead:
                        break
        return out

    def on_open(self, path):
        try:
            nxt = self.next_files(path)
        except Exception as e:
            log.debug("Pre-fetch list for %s: %s", path, e)
            return
        tree = self.fs.tree
        with self.cond:
            # The newest request goes first; stale ones drop off the end.
            for p in reversed(nxt):
                e = tree.files.get(p)
                if e is None or e.key in self.queued:
                    continue
                self.queue.appendleft(e)
                self.queued.add(e.key)
            while len(self.queue) > self.ahead * 4:
                self.queued.discard(self.queue.pop().key)
            self.cond.notify_all()

    def _cached(self, e, size):
        c = self.fs.cache
        return bool(size) and c.has(e.key, 0) and (not self.tail or c.has(e.key, size - 1))

    def _worker(self):
        fs = self.fs
        while True:
            with self.cond:
                while not self.queue:
                    self.cond.wait()
                e = self.queue.popleft()
                self.queued.discard(e.key)
            if fs.is_unavailable(e) or fs.is_stalled(e) or self._cached(e, fs.sizes.get(e.key)):
                continue
            slot = Stream(fs, e, 0)
            slot.busy = True  # not taken as idle; but a player or a real read may take it
            slot.background = True
            deadline = time.time() + 20
            while not fs.pool.try_acquire(slot, reserve=2):  # leave room for players opening files
                if time.time() > deadline:
                    break
                time.sleep(0.25)
            else:
                try:
                    self._fetch(e, slot)
                except Exception as ex:
                    log.debug("Pre-fetch %s: %s", e.key, ex)
                finally:
                    fs.pool.release(slot)

    def _fetch(self, e, slot=None):
        fs, cache = self.fs, self.fs.cache
        known = fs.sizes.get(e.key, 0)
        r = fs.fetch(e, f"bytes=0-{self.head - 1}", (15, 30), slot)
        try:
            if r.status_code != 206:
                return  # unavailable, or no range support: leave it to the normal path
            total = range_total(r)
            data = read_n(r, self.head)
        finally:
            r.close()
        resized = False
        if total and total != known:
            if known:
                fs.set_size(e, total, known, count=False)
                resized = True
            else:
                fs.learn_size(e, total)
        size = total or known
        if not size:
            return
        fs.stats.add_bytes(len(data))
        cache.put(e.key, 0, data, size)
        if self.tail and size > self.head:
            start = max(self.head, size - self.tail)
            start -= start % BLOCK
            r = fs.fetch(e, f"bytes={start}-", (15, 30), slot)
            try:
                if r.status_code == 206:
                    data = read_n(r, size - start)
                    fs.stats.add_bytes(len(data))
                    cache.put(e.key, start, data, size)
            finally:
                r.close()
        fs.stats.prefetch(resized)


def _parent(path):
    return path.rsplit("/", 1)[0] or "/"


def _top_new(folder, existing):
    """Climb from folder to the highest folder that isn't in `existing`."""
    while folder != "/" and _parent(folder) != "/" and _parent(folder) not in existing:
        folder = _parent(folder)
    return folder


def mount_changes(old, new):
    """{folder: "Created" | "Modified" | "Deleted"} between two trees, in the form the Emby
    notifier takes: the highest new (or gone) folder of each added (or removed) file, or
    the file's folder when that already existed."""
    out = {}
    for p in new.files.keys() - old.files.keys():
        top = _top_new(_parent(p), old.dirs)
        out[top] = "Created" if top not in old.dirs else out.get(top, "Modified")
    for p in old.files.keys() - new.files.keys():
        top = _top_new(_parent(p), new.dirs)
        out[top] = "Deleted" if top not in new.dirs else out.get(top, "Modified")
    out.pop("/", None)
    return {k.lstrip("/"): v for k, v in out.items()}


def changed_folders(old, new):
    """Folders to rescan after a refresh: the folder of each added or removed file,
    or, when a whole show or movie folder is new (or gone), that folder."""
    out = set()
    for p in new.files.keys() - old.files.keys():
        out.add(_top_new(_parent(p), old.dirs))
    for p in old.files.keys() - new.files.keys():
        out.add(_top_new(_parent(p), new.dirs))
    # A folder already covered by a changed parent needn't be scanned separately.
    def covered(f):
        while f != "/":
            f = _parent(f)
            if f in out:
                return True
        return False
    out = {f for f in out if not covered(f)}
    out.discard("/")
    return out


class PlexNotifier:
    """Asks Plex to scan only the folders a refresh changed.

    Plex's own "scan automatically when changes are detected" relies on file
    change notifications, which a FUSE mount never sends. So after each refresh
    this finds the Plex libraries whose folders cover the mount and sends a
    partial scan for each changed show or movie folder, the way Autoscan does
    for Sonarr. A library with a lot of changes gets one full scan instead.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers.update({"X-Plex-Token": cfg.plex_token, "Accept": "application/xml"})
        self.lock = threading.Lock()

    def _get(self, endpoint, **params):
        r = self.s.get(self.cfg.plex_url + endpoint, params=params, timeout=30)
        r.raise_for_status()
        return r

    def sections(self):
        """[(key, title, [locations])] for every Plex library."""
        import xml.etree.ElementTree as ET
        root = ET.fromstring(self._get("/library/sections").content)
        return [(d.get("key"), d.get("title"),
                 [loc.get("path", "").rstrip("/") for loc in d.findall("Location")])
                for d in root.findall("Directory")]

    def check(self):
        """Log which Plex libraries use the mount. Returns (ok, message)."""
        try:
            secs = self.sections()
        except Exception as e:
            return False, f"Plex: can't reach {self.cfg.plex_url}: {scrub(e)}"
        base = self.cfg.plex_path
        mine = [(t, [l for l in locs if l == base or l.startswith(base + "/")])
                for _, t, locs in secs]
        mine = [(t, ls) for t, ls in mine if ls]
        if not mine:
            return True, (f"Plex: connected, but no library uses a folder under {base}. "
                          "Check PLEX_PATH (the mount's path as Plex sees it).")
        return True, "Plex: will scan changed folders in " + ", ".join(
            f"{t} ({', '.join(ls)})" for t, ls in mine)

    def notify(self, folders):
        """Send partial scans for the changed folders (mount paths). Returns a summary."""
        with self.lock:
            secs = self.sections()
            base = self.cfg.plex_path
            by_section = collections.defaultdict(list)
            outside = 0
            for f in sorted(folders):
                plex_path = base + f
                best = None
                for key, title, locs in secs:
                    for loc in locs:
                        if (plex_path == loc or plex_path.startswith(loc + "/")) and \
                                (best is None or len(loc) > len(best[2])):
                            best = (key, title, loc)
                if best:
                    by_section[(best[0], best[1])].append(plex_path)
                else:
                    outside += 1
            sent, full = 0, []
            for (key, title), paths in by_section.items():
                if len(paths) > self.cfg.plex_scan_max:
                    self._get(f"/library/sections/{key}/refresh")
                    full.append(title)
                    log.info("Plex: %d folders changed in %s; scanning the whole library",
                             len(paths), title)
                    continue
                for path in paths:
                    self._get(f"/library/sections/{key}/refresh", path=path)
                    sent += 1
                    time.sleep(0.05)
                log.info("Plex: asked %s to scan %d changed folder%s", title, len(paths),
                         "" if len(paths) == 1 else "s")
            if outside:
                log.debug("Plex: %d changed folders aren't in any Plex library", outside)
            return {"time": int(time.time()), "folders": sent, "full": full,
                    "libraries": sorted(t for _, t in by_section), "outside": outside}


class EmbyNotifier:
    """Tells Emby which .strm folders a sync changed (Library/Media/Updated), so it
    checks just those instead of waiting for a full library scan, which can take
    hours on a big library. Libraries with real-time monitoring would notice by
    themselves; this covers the ones without it.
    """

    BATCH = 100

    def __init__(self, cfg, strm_root):
        self.cfg = cfg
        self.root = strm_root
        # The .strm folder and the mount, as Emby sees them; changes are reported for the
        # libraries under whichever one they use.
        self.base = (cfg.emby_path or (strm_root or "").rstrip("/")) if strm_root else ""
        self.s = requests.Session()
        self.s.headers.update({"X-Emby-Token": cfg.emby_key, "Accept": "application/json"})
        self.lock = threading.Lock()

    @property
    def mount_base(self):
        return getattr(self.cfg, "emby_mount_path", "")

    def _url(self, endpoint):
        u = self.cfg.emby_url
        return u + ("" if u.endswith("/emby") else "/emby") + endpoint

    def scan_running(self):
        """Whether Emby's library scan is going (it holds item refreshes until it ends)."""
        r = self.s.get(self._url("/ScheduledTasks"), params={"IsHidden": "false"}, timeout=30)
        r.raise_for_status()
        return any(t.get("Key") == "RefreshLibrary" and t.get("State") != "Idle" for t in r.json())

    def missing_details(self, days):
        """Ids of movies and shows added in the last `days` days that have neither a
        description nor a poster."""
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
        r = self.s.get(self._url("/Items"), params={
            "Recursive": "true", "IncludeItemTypes": "Movie,Series", "MinDateCreated": since,
            "Fields": "Overview", "EnableUserData": "false", "Limit": 20000}, timeout=300)
        r.raise_for_status()
        return [str(it["Id"]) for it in r.json().get("Items", [])
                if not it.get("Overview") and "Primary" not in (it.get("ImageTags") or {})]

    def refresh(self, item_id):
        r = self.s.post(self._url(f"/Items/{item_id}/Refresh"), params={
            "Recursive": "true", "MetadataRefreshMode": "FullRefresh", "ImageRefreshMode": "FullRefresh",
            "ReplaceAllMetadata": "false", "ReplaceAllImages": "false"}, timeout=30)
        r.raise_for_status()

    def libraries(self):
        """[(name, item id, [folders])] for every Emby library."""
        r = self.s.get(self._url("/Library/VirtualFolders"), timeout=30)
        r.raise_for_status()
        return [(lib.get("Name", ""), str(lib.get("ItemId") or ""),
                 [loc.rstrip("/") for loc in lib.get("Locations") or []]) for lib in r.json()]

    def locations(self):
        """{library name: [folders]} for every Emby library."""
        return {n: locs for n, _, locs in self.libraries()}

    def check(self):
        """Log which Emby libraries use the .strm folder. Returns (ok, message)."""
        try:
            libs = self.locations()
        except Exception as e:
            return False, f"Emby: can't reach {self.cfg.emby_url}: {scrub(e)}"
        bases = [b for b in (self.base, self.mount_base) if b]
        mine = {n: [l for l in locs if any(l == b or l.startswith(b + "/") for b in bases)]
                for n, locs in libs.items()}
        mine = {n: ls for n, ls in mine.items() if ls}
        if not mine:
            return True, (f"Emby: connected, but no library uses a folder under {' or '.join(bases)}. "
                          "Check EMBY_PATH (the .strm folder's path as Emby sees it) and "
                          "EMBY_MOUNT_PATH (the mount's).")
        return True, "Emby: will report changed folders in " + ", ".join(
            f"{n} ({', '.join(ls)})" for n, ls in sorted(mine.items()))

    def _children(self, parent_id):
        """{path: item id} of a folder's direct sub-folders in Emby."""
        r = self.s.get(self._url("/Items"), params={
            "ParentId": parent_id, "IncludeItemTypes": "Folder,Series", "Recursive": "false",
            "Fields": "Path", "EnableImages": "false", "EnableUserData": "false"}, timeout=120)
        r.raise_for_status()
        return {(i.get("Path") or "").rstrip("/"): str(i["Id"])
                for i in r.json().get("Items") or [] if i.get("Path")}

    def _validate(self, item_id):
        """Have Emby look for new and removed items directly in this folder, without
        re-checking everything below it."""
        r = self.s.post(self._url(f"/Items/{item_id}/Refresh"), params={
            "Recursive": "false", "MetadataRefreshMode": "ValidationOnly",
            "ImageRefreshMode": "ValidationOnly", "ReplaceAllMetadata": "false",
            "ReplaceAllImages": "false"}, timeout=60)
        r.raise_for_status()

    def notify(self, changes, base=None):
        """changes: {relative folder: "Created" | "Modified" | "Deleted"}, under `base` (the
        .strm folder as Emby sees it, unless given). Returns a summary.

        A folder Emby already knows (a season, or a movie that changed) is reported as
        changed, and Emby refreshes just that folder. A folder that's new or gone isn't:
        Emby would refresh the nearest folder it knows instead, recursively, which for a
        new movie means re-checking every movie in its category (hours, for a big one).
        For those, xtreamfs asks Emby to look only directly inside the parent folder.
        """
        base = base or self.base
        with self.lock:
            libs = self.libraries()
            updates, parents, outside = [], {}, 0
            for rel, kind in sorted(changes.items()):
                path = base + "/" + rel.strip("/")
                lib = next(((lid, locs) for _, lid, locs in libs
                            if any(path == l or path.startswith(l + "/") for l in locs)), None)
                if not lib:
                    outside += 1
                elif kind == "Modified":
                    updates.append({"Path": path, "UpdateType": kind})
                else:
                    parents.setdefault(os.path.dirname(path), (lib, kind))
            # A new or removed folder right at the top of a library (a new show in TV) is left to Emby: asking
            # Emby to look at a whole library makes it re-check everything in it, even when told not to go deeper.
            # Libraries with real-time monitoring pick these up by themselves; the others at the library scan.
            roots = {l for _, _, locs in libs for l in locs}
            at_root = [p for p in parents if p in roots]
            for p in at_root:
                del parents[p]
            known = {}   # folder path -> Emby item id, for a library's top folders
            validated, fallback = 0, []
            looked = set()
            for parent, ((lid, locs), kind) in sorted(parents.items()):
                if parent not in known and lid not in looked:
                    looked.add(lid)
                    try:
                        known.update(self._children(lid))
                    except Exception as e:
                        log.debug("Emby: couldn't list library %s: %s", lid, scrub(e))
                item = known.get(parent)
                if item:
                    self._validate(item)
                    validated += 1
                    time.sleep(0.2)
                else:
                    fallback.append(parent)   # deeper than a library's top folders: report the change
            for parent in fallback:
                kind = parents[parent][1]
                for rel, k in changes.items():
                    path = base + "/" + rel.strip("/")
                    if os.path.dirname(path) == parent and k == kind:
                        updates.append({"Path": path, "UpdateType": k})
            for i in range(0, len(updates), self.BATCH):
                r = self.s.post(self._url("/Library/Media/Updated"),
                                json={"Updates": updates[i:i + self.BATCH]}, timeout=60)
                r.raise_for_status()
                time.sleep(0.5)
            counts = collections.Counter(u["UpdateType"] for u in updates)
            new_gone = sum(1 for k in changes.values() if k != "Modified")
            if updates or validated:
                log.info("Emby: %d changed folder%s reported%s; %d folder%s checked for new or removed "
                         "titles (%d added or removed)", len(updates), "" if len(updates) == 1 else "s",
                         (" (" + ", ".join(f"{v} {k.lower()}" for k, v in sorted(counts.items())) + ")")
                         if updates else "", validated, "" if validated == 1 else "s", new_gone)
            if at_root:
                log.info("Emby: %d new or removed title%s directly in a library folder left to Emby's own "
                         "monitoring or library scan", len(at_root), "" if len(at_root) == 1 else "s")
            if outside:
                log.debug("Emby: %d changed folders aren't in any Emby library", outside)
            return {"time": int(time.time()), "folders": len(updates) + validated,
                    "reported": len(updates), "checked": validated, "outside": outside}


# --------------------------------------------------------------------------
# Filesystem
# --------------------------------------------------------------------------


_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _x(v):
    """Text for an XML element: escaped, without characters XML forbids."""
    return (_XML_BAD.sub("", str(v)).replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def _first_url(v):
    """The first http(s) URL in a field that may be a URL, a list, or a list's text."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    m = re.search(r"https?://[^\s'\"\],]+", str(v or ""))
    return m.group(0) if m else ""


def _num(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _nfo(root, fields):
    """Build an NFO document. `fields` is a list of (tag, value) pairs; empty
    values are left out, and a value that is already XML is passed through."""
    lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', f"<{root}>"]
    for tag, val in fields:
        if val in (None, "", [], 0):
            continue
        if tag == "_raw":
            lines.append(f"  {val}")
        else:
            lines.append(f"  <{tag}>{_x(val)}</{tag}>")
    lines.append(f"</{root}>")
    return "\n".join(lines) + "\n"


def _ids(tmdb):
    if not tmdb:
        return []
    return [("_raw", f'<uniqueid type="tmdb" default="true">{_x(tmdb)}</uniqueid>'),
            ("tmdbid", tmdb)]


def _date(v):
    v = str(v or "")[:10]
    return v if re.match(r"\d{4}-\d{2}-\d{2}$", v) else ""


def _split(v, limit=None):
    out = [x.strip() for x in re.split(r"\s*[,/]\s*", str(v or "")) if x.strip()]
    return out[:limit] if limit else out


def _trailer(v):
    v = str(v or "").strip()
    if re.fullmatch(r"[\w-]{6,20}", v):  # a bare YouTube video ID
        return f"https://www.youtube.com/watch?v={v}"
    return v if v.startswith("http") else ""


def _img_ext(url):
    m = re.search(r"\.(jpe?g|png|webp)(?:[?#]|$)", url, re.I)
    return {"jpeg": "jpg"}.get(m.group(1).lower(), m.group(1).lower()) if m else "jpg"


def movie_art(m, info=None):
    """(poster URL, backdrop URL) for a movie, preferring its full details."""
    info = info or {}
    return (_first_url(info.get("movie_image")) or _first_url(m.get("stream_icon")),
            _first_url(info.get("backdrop")))


def movie_nfo(m, strip_prefix, info=None):
    """A movie's .nfo. `info` is its trimmed get_vod_info details, when fetched."""
    info = info or {}
    released = _date(info.get("releasedate") or m.get("releaseDate"))
    title, year = split_year(clean_title(m.get("name"), strip_prefix),
                             m.get("year") or m.get("releaseDate") or released[:4] or None)
    secs = _num(info.get("duration_secs"))
    poster, fanart = movie_art(m, info)
    fields = [("title", title), ("year", year),
              ("rating", _num(info.get("rating")) or _num(m.get("rating"))),
              ("plot", info.get("plot") or m.get("plot")),
              ("runtime", int(secs // 60) if secs and secs >= 60 else None),
              ("premiered", released), ("mpaa", info.get("mpaa"))]
    fields += [("genre", g) for g in _split(info.get("genre") or m.get("genre"))]
    fields += [("director", d) for d in _split(info.get("director"))]
    fields += _ids(tmdb_of(m))
    if poster:
        fields.append(("_raw", f'<thumb aspect="poster">{_x(poster)}</thumb>'))
    if fanart:
        fields.append(("_raw", f"<fanart><thumb>{_x(fanart)}</thumb></fanart>"))
    for name in _split(info.get("cast"), 20):
        fields.append(("_raw", f"<actor><name>{_x(name)}</name></actor>"))
    fields.append(("trailer", _trailer(info.get("youtube_trailer"))))
    return _nfo("movie", fields)


def show_nfo(s, strip_prefix):
    title, year = split_year(clean_title(s.get("name"), strip_prefix),
                             s.get("year") or s.get("releaseDate"))
    fields = [("title", title), ("year", year), ("plot", s.get("plot")),
              ("premiered", _date(s.get("releaseDate"))), ("rating", _num(s.get("rating")))]
    for g in re.split(r"\s*[,/]\s*", str(s.get("genre") or "")):
        if g:
            fields.append(("genre", g))
    fields += _ids(tmdb_of(s))
    poster, fanart = _first_url(s.get("cover")), _first_url(s.get("backdrop_path"))
    if poster:
        fields.append(("_raw", f'<thumb aspect="poster">{_x(poster)}</thumb>'))
    if fanart:
        fields.append(("_raw", f"<fanart><thumb>{_x(fanart)}</thumb></fanart>"))
    for name in str(s.get("cast") or "").split(",")[:20]:
        if name.strip():
            fields.append(("_raw", f"<actor><name>{_x(name.strip())}</name></actor>"))
    if s.get("director"):
        fields.append(("director", s.get("director")))
    return _nfo("tvshow", fields)


def episode_nfo(ep, season, num):
    info = ep.get("info") or {}
    if not isinstance(info, dict):
        info = {}
    secs = _num(info.get("duration_secs"))
    thumb = _first_url(info.get("movie_image"))
    title = str(ep.get("title") or "")
    # Providers often title episodes "Show S01E02" (no real title) or
    # "Show - S01E02 - Real Title"; keep only the real title.
    m = re.search(r"S\d+\s*E\d+(?:\s*-\s*(.*\S))?\s*$", title, re.I)
    if m:
        title = m.group(1) or info.get("name") or ""
    return _nfo("episodedetails", [
        ("title", title), ("season", season), ("episode", num),
        ("plot", info.get("plot")), ("aired", _date(info.get("releaseDate") or info.get("air_date"))),
        ("rating", _num(info.get("rating"))),
        ("runtime", int(secs // 60) if secs else None),
        ("_raw", f"<thumb>{_x(thumb)}</thumb>" if thumb else ""),
    ])


class ThemeFinder:
    """Finds TV theme songs for shows and writes them as theme.mp3 in the .strm folder.

    Themes come from Plex's theme server, which has one MP3 per TVDB series id. The
    catalog only carries TMDB ids, so each show's TVDB id is looked up on TMDB once.
    Results are kept in themes.json: a show whose theme was found isn't asked about
    again, and one with no theme (or no TVDB id) is asked again after THEME_RETRY_DAYS.
    Each sync looks up at most THEME_LOOKUPS shows, so a big catalog is covered over
    several syncs instead of all at once.
    """

    PLEX = "http://tvthemes.plexapp.com/{}.mp3"
    TMDB = "https://api.themoviedb.org/3/tv/{}/external_ids"
    MIN_BYTES = 16 * 1024
    MAX_BYTES = 25 * 1024 * 1024
    FAILED_RETRY = 12 * 3600
    REFUSED_IN_A_ROW = 5  # this many refusals (401/403) in a row: the server is turning us away
    REFUSED_PAUSE = 86400  # ...so theme downloads pause this long, then are tried again

    def __init__(self, cfg):
        self.configure(cfg)
        self.path = os.path.join(cfg.cache_dir, "themes.json")
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "xtreamfs"
        self.lock = threading.Lock()
        try:
            with open(self.path) as f:
                self.state = json.load(f)  # TMDB id -> {"v": TVDB id, "s": status, "t": checked}
        except (OSError, ValueError):
            self.state = {}
        self.last = {}
        self.refused_until = 0  # Plex's theme server turned us away: don't ask until then

    def configure(self, cfg):
        """Apply settings (also used when they're changed on the settings page)."""
        self.key = cfg.tmdb_key
        self.limit = cfg.theme_lookups
        self.retry = cfg.theme_retry_days * 86400
        if not self.key:
            log.warning("Themes: theme songs are on but TMDB_API_KEY is empty; "
                        "no TVDB ids can be found, so no new themes will be added")

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.path)

    def _due(self, st, now):
        if not st:
            return True
        age = now - st.get("t", 0)
        if st.get("s") == "found":
            return False
        if st.get("s") == "error":
            return age >= self.FAILED_RETRY
        return age >= self.retry  # "none" or "noid"

    def plan(self, shows, old, want, root):
        """Keep themes already on disk, and list shows to fetch this sync (up to the limit).
        Fills in `want` for kept files so the sync doesn't delete them."""
        now = time.time()
        jobs, lookups = [], 0
        for show_dir, (tmdb, mtime) in shows.items():
            rel = os.path.join(show_dir, "theme.mp3")
            st = self.state.get(tmdb) if tmdb else None
            have = (old.get(rel) or "").startswith("theme:") and os.path.exists(os.path.join(root, rel))
            if have and st and st.get("s") == "found" and old[rel] == "theme:" + st.get("v", ""):
                want[rel] = old[rel]
                continue
            if have:
                want[rel] = old[rel]  # keep it until a replacement is downloaded
            if not tmdb or not tmdb.isdigit():
                continue
            if st and st.get("s") == "found" and st.get("v"):
                jobs.append((rel, tmdb, mtime))  # known theme, file missing: just download it
                continue
            if not self.key and not (st and st.get("v")):
                continue
            if lookups < self.limit and self._due(st, now):
                lookups += 1
                jobs.append((rel, tmdb, mtime))
        return jobs

    def _tvdb(self, tmdb):
        url = self.TMDB.format(tmdb)
        headers, params = {}, {}
        if len(self.key) > 40:  # a v4 read access token
            headers["Authorization"] = "Bearer " + self.key
        else:
            params["api_key"] = self.key
        for attempt in range(3):
            r = self.s.get(url, params=params, headers=headers, timeout=20)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 404:
                return None
            if r.status_code == 401:
                raise PermissionError("TMDB rejected TMDB_API_KEY (HTTP 401)")
            r.raise_for_status()
            v = r.json().get("tvdb_id")
            return str(v) if v else None
        raise IOError("TMDB rate limit")

    @classmethod
    def _is_mp3(cls, data):
        if not cls.MIN_BYTES <= len(data) <= cls.MAX_BYTES:
            return False
        if data[:3] == b"ID3":
            return True
        b1 = data[1]
        return data[0] == 0xFF and (b1 & 0xE0) == 0xE0 and (b1 & 0x18) != 0x08 and (b1 & 0x06) != 0

    def fetch(self, jobs, want, root, save_manifest):
        """Look up and download themes for `jobs`. Returns how many files were written."""
        t0 = time.time()
        counts = collections.Counter()
        tmdb_ok = bool(self.key)
        if jobs and time.time() < self.refused_until:
            log.info("Themes: Plex's theme server was refusing requests; trying again at %s",
                     time.strftime("%Y-%m-%d %H:%M", time.localtime(self.refused_until)))
            return 0
        log.info("Themes: checking %d shows", len(jobs))
        refused = 0
        for i, (rel, tmdb, mtime) in enumerate(jobs, 1):
            st = dict(self.state.get(tmdb) or {})
            try:
                tvdb = st.get("v")
                if not tvdb:
                    if not tmdb_ok:
                        continue
                    tvdb = self._tvdb(tmdb)
                    if not tvdb:
                        st.update(s="noid", t=time.time())
                        counts["noid"] += 1
                        continue
                    st["v"] = tvdb
                r = self.s.get(self.PLEX.format(tvdb), timeout=30)
                if r.status_code in (401, 403):
                    # Turned away, not "no theme": leave this show's state as it was.
                    refused += 1
                    counts["refused"] += 1
                    if tvdb and not st.get("v"):
                        st["v"] = tvdb
                    if refused >= self.REFUSED_IN_A_ROW:
                        self.refused_until = time.time() + self.REFUSED_PAUSE
                        log.warning("Themes: Plex's theme server is refusing requests (HTTP %d); "
                                    "pausing theme downloads until %s. Themes already saved are kept.",
                                    r.status_code, time.strftime("%Y-%m-%d %H:%M",
                                                                 time.localtime(self.refused_until)))
                        break
                    continue
                refused = 0
                if r.status_code in (404, 410):
                    st.update(s="none", t=time.time())
                    counts["none"] += 1
                    continue
                if r.status_code != 200 or not self._is_mp3(r.content):
                    st.update(s="error", t=time.time())
                    counts["error"] += 1
                    continue
                full = os.path.join(root, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(r.content)
                os.utime(tmp, (mtime, mtime))
                os.replace(tmp, full)
                want[rel] = "theme:" + tvdb
                st.update(s="found", t=time.time())
                counts["found"] += 1
            except PermissionError as e:
                log.error("Themes: %s; skipping TMDB lookups this sync", e)
                tmdb_ok = False
            except Exception as e:
                log.debug("Themes: %s: %s", rel, e)
                st.update(s="error", t=time.time())
                counts["error"] += 1
            finally:
                if st:
                    with self.lock:
                        self.state[tmdb] = st
                if i % 100 == 0 or i == len(jobs):
                    STATUS["strm"] = dict(STATUS["strm"] or {}, themes_progress=[i, len(jobs)])
                    self.save()
                    save_manifest(want)
                time.sleep(0.25)
        self.save()
        save_manifest(want)
        self.last = dict(counts, time=int(time.time()), checked=len(jobs))
        log.info("Themes: %d saved, %d not on Plex, %d without a TVDB id, %d failed%s in %.0fs",
                 counts["found"], counts["none"], counts["noid"], counts["error"],
                 f", {counts['refused']} refused" if counts["refused"] else "", time.time() - t0)
        return counts["found"]

    def summary(self):
        c = collections.Counter(v.get("s") for v in self.state.values())
        return {"found": c["found"], "none": c["none"], "noid": c["noid"], "error": c["error"],
                "known": len(self.state), "last": self.last}


class StrmWriter:
    """Keeps a folder of .strm files in step with the tree.

    Each video file in the mount gets a matching .strm file holding its
    provider URL, in the same folder layout. Only new or changed files are
    written and removed titles are deleted, so a refresh with few changes
    touches few files. File dates match the mount's, so media servers don't
    see unchanged titles as modified.
    """

    def __init__(self, root, cache_dir, nfo=False, strip_prefix=True, lock=False,
                 details=None, movie_details=False, artwork=False, user_agent=None, themes=None):
        self.root = root
        self.nfo = nfo
        self.lock_nfo = lock
        self.strip_prefix = strip_prefix
        self.details = details if details is not None else {}  # details_key -> cache entry
        self.movie_details = movie_details  # use full details (and write movie .nfo files)
        self.artwork = artwork              # download poster.jpg / fanart.jpg per movie
        self.user_agent = user_agent
        self.themes = themes                # ThemeFinder, or None when SERIES_THEMES is off
        self._again = None  # a sync requested while one was running
        self.on_change = None  # called with {relative folder: "Created"/"Modified"/"Deleted"} after a sync
        self.manifest_path = os.path.join(cache_dir, "strm_manifest.json")
        self.lock = threading.Lock()

    def _load(self):
        try:
            with open(self.manifest_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self, manifest):
        tmp = self.manifest_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(manifest, f)
        os.replace(tmp, self.manifest_path)

    def sync(self, tree, skip=lambda entry: False, download=True):
        """Bring the folder in line with `tree`. download=False writes the .strm and .nfo
        files but leaves artwork downloads for a later sync."""
        if not self.lock.acquire(blocking=False):
            # Run it again with the newest tree once the current sync (which may be
            # downloading artwork for a while) finishes, so no update is lost.
            self._again = (tree, skip)
            log.info("STRM: a sync is already running; this one runs when it finishes")
            return
        try:
            t0 = time.time()
            STATUS["strm"] = dict(STATUS["strm"] or {}, running=True, started=int(t0))
            old = self._load()
            want = {}       # relative path -> manifest value (URL, or "nfo:<hash>")
            written = removed = nfos = 0
            changes = {}    # relative folder -> "Created" / "Modified" / "Deleted"

            def note_dir(rel_dir, created):
                if created:
                    changes[rel_dir] = "Created"
                else:
                    changes.setdefault(rel_dir, "Modified")

            def put(rel, text, tag, mtime):
                """Write `text` to `rel` unless the manifest says it's already there."""
                nonlocal written
                want[rel] = tag
                full = os.path.join(self.root, rel)
                if old.get(rel) == tag and os.path.exists(full):
                    return
                # The highest folder this creates (a new show or movie) is what Emby needs to hear about.
                d = os.path.dirname(rel)
                top = None
                while d and not os.path.isdir(os.path.join(self.root, d)):
                    top, d = d, os.path.dirname(d)
                note_dir(top or os.path.dirname(rel), top is not None)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                os.utime(tmp, (mtime, mtime))
                os.replace(tmp, full)
                written += 1

            def put_nfo(rel, text, mtime):
                nonlocal nfos
                nfos += 1
                if self.lock_nfo:
                    # <lockdata> tells Emby/Jellyfin not to replace these details online.
                    end = text.rindex("</")
                    text = text[:end] + "  <lockdata>true</lockdata>\n" + text[end:]
                put(rel, text, "nfo:" + hashlib.sha1(text.encode()).hexdigest()[:16], mtime)

            shows_done = set()
            shows = {}  # show folder -> (TMDB id, mtime), for theme songs
            art = {}  # movie folder -> {file name: (URL, mtime)}
            for path, e in tree.files.items():
                if skip(e):
                    continue
                base = os.path.splitext(path.lstrip("/"))[0]
                put(base + ".strm", e.url + "\n", e.url, e.mtime)
                if not e.meta:
                    continue
                if self.themes and e.meta[0] == "e":
                    show_dir = os.path.dirname(os.path.dirname(base))  # <show>/Season NN/<file>
                    if show_dir not in shows:
                        shows[show_dir] = (str(tmdb_of(e.meta[2]) or "").strip(), e.mtime)
                movie = e.meta[0] == "m"
                if not (self.nfo or (movie and (self.movie_details or self.artwork))):
                    continue
                try:
                    if movie:
                        m = e.meta[1]
                        info = ((self.details.get(details_key(m)) or {}).get("i")
                                if self.movie_details else None)
                        if self.nfo or self.movie_details:
                            put_nfo(base + ".nfo", movie_nfo(m, self.strip_prefix, info), e.mtime)
                        folder = os.path.dirname(base)
                        if self.artwork and folder and folder not in art:
                            art[folder] = {}
                            for name, url in zip(("poster", "fanart"), movie_art(m, info)):
                                if url:
                                    art[folder][f"{name}.{_img_ext(url)}"] = (url, e.mtime)
                    else:
                        ep, show = e.meta[1], e.meta[2]
                        m = re.search(r"S(\d+)E(\d+)", os.path.basename(base))
                        season, num = (int(m.group(1)), int(m.group(2))) if m else (None, None)
                        put_nfo(base + ".nfo", episode_nfo(ep, season, num), e.mtime)
                        show_dir = os.path.dirname(os.path.dirname(base))  # <show>/Season NN/<file>
                        if show_dir not in shows_done:
                            shows_done.add(show_dir)
                            put_nfo(os.path.join(show_dir, "tvshow.nfo"),
                                    show_nfo(show, self.strip_prefix), e.mtime)
                except Exception as err:  # one odd catalog record shouldn't stop the sync
                    log.debug("NFO for %s skipped: %s", path, err)
            # Artwork already on disk is kept; new or changed images are downloaded below.
            # An image waiting to be replaced keeps its old file (and entry) until then.
            downloads = []
            for folder, files in art.items():
                for name, (url, mtime) in files.items():
                    rel = os.path.join(folder, name)
                    tag = "img:" + url
                    if old.get(rel) == tag and os.path.exists(os.path.join(self.root, rel)):
                        want[rel] = tag
                    else:
                        if rel in old:
                            want[rel] = old[rel]
                        downloads.append((rel, url, mtime))
            theme_jobs = self.themes.plan(shows, old, want, self.root) if self.themes else []
            for rel in old:
                if rel not in want:
                    try:
                        os.remove(os.path.join(self.root, rel))
                        removed += 1
                    except FileNotFoundError:
                        pass
                    d = os.path.dirname(os.path.join(self.root, rel))
                    gone = None
                    while d.startswith(self.root) and d != self.root:
                        try:
                            os.rmdir(d)  # only succeeds once the folder is empty
                        except OSError:
                            break
                        gone, d = d, os.path.dirname(d)
                    if gone:
                        changes[os.path.relpath(gone, self.root)] = "Deleted"
                    else:
                        changes.setdefault(os.path.dirname(rel), "Modified")
            self._save(want)
            log.info("STRM: %d files in %s, %d of them .nfo (%d written, %d removed) in %.0fs",
                     len(want), self.root, nfos, written, removed, time.time() - t0)
            if changes and self.on_change and old:
                # A folder inside one that's also reported needn't be reported separately.
                keep = {}
                for f in sorted(changes, key=len):
                    p = f
                    while p and p not in keep:
                        p = os.path.dirname(p)
                    if not p:
                        keep[f] = changes[f]
                threading.Thread(target=self.on_change, args=(keep,), daemon=True).start()
            images = self._download_art(downloads, want) if downloads and download else 0
            themes = self.themes.fetch(theme_jobs, want, self.root, self._save) \
                if theme_jobs and download else 0
            STATUS["strm"] = {"running": False, "time": int(time.time()), "files": len(want),
                              "nfo": nfos, "written": written + images + themes, "removed": removed,
                              "images": images, "themes": themes,
                              "seconds": round(time.time() - t0)}
            if self.themes:
                STATUS["themes"] = self.themes.summary()
        except Exception as e:
            log.error("STRM sync failed: %s", e)
            STATUS["strm"] = {"running": False, "time": int(time.time()), "error": scrub(e)}
        finally:
            self.lock.release()
            again, self._again = self._again, None
            if again:
                self.sync_in_background(*again)

    def _download_art(self, jobs, want, workers=4):
        """Download movie posters and backdrops. Returns how many were saved."""
        import concurrent.futures
        local = threading.local()
        log.info("Artwork: downloading %d images", len(jobs))
        t0 = time.time()

        def one(job):
            rel, url, mtime = job
            if not hasattr(local, "s"):
                local.s = requests.Session()
                if self.user_agent:
                    local.s.headers["User-Agent"] = self.user_agent
            try:
                r = local.s.get(url, timeout=30)
                if r.status_code != 200 or len(r.content) < 1000 or \
                        not r.headers.get("Content-Type", "image").startswith("image"):
                    return rel, url, False
                full = os.path.join(self.root, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                tmp = full + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(r.content)
                os.utime(tmp, (mtime, mtime))
                os.replace(tmp, full)
                return rel, url, True
            except Exception as e:
                log.debug("Artwork %s: %s", rel, e)
                return rel, url, False

        saved = failed = 0
        last_log = t0
        with concurrent.futures.ThreadPoolExecutor(workers) as pool:
            for i, (rel, url, ok) in enumerate(pool.map(one, jobs), 1):
                if ok:
                    want[rel] = "img:" + url
                    saved += 1
                else:
                    failed += 1
                if i % 500 == 0 or i == len(jobs):
                    STATUS["strm"] = dict(STATUS["strm"] or {}, art=[i, len(jobs)])
                    self._save(want)
                if time.time() - last_log >= 60:
                    spent = time.time() - t0
                    log.info("Artwork: %d/%d (%d%%), about %d min left", i, len(jobs),
                             i * 100 // len(jobs), round(spent / i * (len(jobs) - i) / 60))
                    last_log = time.time()
        log.info("Artwork: %d saved, %d failed (tried again next sync) in %.0fs",
                 saved, failed, time.time() - t0)
        return saved

    def sync_in_background(self, tree, skip):
        threading.Thread(target=self.sync, args=(tree, skip), daemon=True).start()


class XtreamFS(fuse.Operations):
    use_ns = True

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.xt = Xtream(cfg)
        self.http = requests.Session()
        # Room to keep more finished connections per provider server for reuse (the
        # default 10 is less than our connection limit, so bursts logged "pool is full").
        adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self.http.mount("http://", adapter)
        self.http.mount("https://", adapter)
        self.http.headers["User-Agent"] = cfg.user_agent
        self.pool = ConnectionPool(cfg.max_streams, cfg)
        self.stats = Stats()
        clear_read_ahead_dir(cfg)
        self.cache = EdgeCache(cfg.cache_mb * 2**20, cfg.cache_edge_mb * 2**20)
        self.resolved = {}  # (entry key, account, route) -> (final URL after redirects, time resolved)
        self.proxy_down = {}  # proxy URL -> (go direct until, why)
        self.proxy_speed = {}  # proxy URL -> [window start, bytes, seconds spent downloading]
        self.proxy_lock = threading.Lock()
        self.proxy_exits = {}  # proxy URL -> (where its traffic comes out, time looked up)
        # Titles the mount's second account is refused for (its package may leave some categories
        # out): entry key -> time. These stream on the main account instead, for a day.
        # (title, account) -> when that account refused it and the other served it
        self.refused_on = {}
        self.stalled = {}  # key -> when the provider last sent nothing for it
        self.tree = Tree()
        self.tree_lock = threading.Lock()
        self.handles = {}
        self.next_fh = 1
        self.fh_lock = threading.Lock()
        self.start = int(time.time())

        os.makedirs(cfg.cache_dir, exist_ok=True)
        self.catalog_path = os.path.join(cfg.cache_dir, "catalog.json")
        self.sizes_path = os.path.join(cfg.cache_dir, "sizes.json")
        self.trigger_path = os.path.join(cfg.cache_dir, "refresh")
        self.accept_path = os.path.join(cfg.cache_dir, "accept-shrink")
        self.sizes = self._load_json(self.sizes_path, {})
        self.size_fail = {}
        self.unavail_path = os.path.join(cfg.cache_dir, "unavailable.json")
        self.unavailable = self._load_json(self.unavail_path, {})  # key -> [status, time]
        # Folders shown as modified at a given time (POST /api/touch), so media servers that skip
        # unchanged folders look inside them again: path -> time.
        self.touched_path = os.path.join(cfg.cache_dir, "touched.json")
        self.touched = {k: v for k, v in self._load_json(self.touched_path, {}).items()
                        if time.time() - v < TOUCH_FOR}
        self.unavail_dirty = False
        self.size_lock = threading.Lock()
        self.sizes_dirty = False
        self.plex = None
        if cfg.plex_url and cfg.plex_token:
            self.plex = PlexNotifier(cfg)
            threading.Thread(target=self._plex_check, daemon=True).start()
        self.prefetcher = None
        if cfg.prefetch:
            if self.cache.enabled():
                self.prefetcher = Prefetcher(self, cfg.prefetch, cfg.prefetch_head_mb,
                                             cfg.prefetch_tail_mb)
            else:
                log.warning("PREFETCH is on but the memory cache is off (CACHE_MB or "
                            "CACHE_EDGE_MB is 0); pre-fetch needs it, so it stays off")

        self.details_path = os.path.join(cfg.cache_dir, "movie_details.json")
        self.details = self._load_json(self.details_path, {})
        self.strm = (StrmWriter(cfg.strm_dir, cfg.cache_dir, cfg.strm_nfo, cfg.strip_prefix,
                                cfg.strm_nfo_lock, self.details, cfg.movie_details,
                                cfg.movie_artwork, cfg.user_agent,
                                themes=ThemeFinder(cfg) if cfg.series_themes else None)
                     if cfg.strm_dir else None)
        self.emby = None
        if (self.strm or cfg.emby_mount_path) and cfg.emby_url and cfg.emby_key:
            self.emby = EmbyNotifier(cfg, cfg.strm_dir if self.strm else None)
            threading.Thread(target=self._emby_check, daemon=True).start()
            if cfg.emby_fill_details:
                threading.Thread(target=self._emby_details_loop, daemon=True, name="emby-details").start()
        if self.strm:
            # Emby and posteroverlay are told about each sync's changes (posteroverlay can be set up later).
            self.strm.on_change = self._after_sync
        self.state_path = os.path.join(cfg.cache_dir, "state.json")
        self.state = self._load_json(self.state_path, {})
        catalog = self._load_json(self.catalog_path, None)
        if catalog:
            self.tree, self.state = build_tree(catalog, self.xt,
                                               cfg.strip_prefix, self.state,
                                               cfg.overrides, cfg.movie_layout,
                                               cfg.series_layout)
            log.info("Loaded cached catalog: %d files", len(self.tree.files))
            self._write_category_index(catalog, self.state)
            if self.strm:
                self.strm.sync_in_background(self.tree, self.is_unavailable)
        self.catalog = catalog
        self._summary = (None, None)
        threading.Thread(target=self._refresh_loop, daemon=True).start()
        threading.Thread(target=self._save_sizes_loop, daemon=True).start()
        threading.Thread(target=self._stats_loop, daemon=True).start()
        threading.Thread(target=self._usage_loop, daemon=True).start()
        threading.Thread(target=self._idle_loop, daemon=True).start()
        port = int(os.environ.get("WEB_PORT", "8099") or 0)
        if port:
            try:
                # webui imports this module by name; make sure it gets this same
                # instance (with the live status and log) rather than a fresh copy.
                sys.modules.setdefault("xtreamfs", sys.modules[__name__])
                import webui
                webui.start(self, port, os.environ.get("WEB_PASSWORD", ""))
                log.info("Web page on port %d", port)
            except Exception as e:  # the filesystem matters more than the page
                log.error("Web page failed to start: %s", e)

    # ---- web page support ------------------------------------------------

    def _plex_check(self):
        time.sleep(5)  # let the mount come up first
        ok, msg = self.plex.check()
        (log.info if ok else log.warning)(msg)
        STATUS["plex"] = {"time": int(time.time()), "check": msg}

    def _emby_check(self):
        ok, msg = self.emby.check()
        (log.info if ok else log.warning)(msg)
        STATUS["emby"] = {"time": int(time.time()), "check": msg}

    # Emby details: how often to look, how far back, how often per title, how many per round.
    DETAILS_EVERY = 1800
    DETAILS_DAYS = 7
    DETAILS_RETRY = 20 * 3600
    DETAILS_TRIES = 3
    DETAILS_MAX = 300

    def _emby_details_loop(self):
        path = os.path.join(self.cfg.cache_dir, "emby-details.json")
        tried = self._load_json(path, {})  # item id -> [tries, last time]
        time.sleep(300)
        while True:
            try:
                self._emby_fill_details(tried)
            except Exception as e:
                log.warning("Emby: couldn't check new titles for missing details: %s", scrub(e))
            now = time.time()
            for k in [k for k, v in tried.items() if now - v[1] > self.DETAILS_DAYS * 86400 * 2]:
                tried.pop(k, None)
            self._save_json(path, tried)
            time.sleep(self.DETAILS_EVERY)

    def _emby_fill_details(self, tried):
        """Ask Emby to refresh new titles that have no description or poster. Emby holds
        refreshes while its library scan runs, and titles it added meanwhile never get one,
        so this only runs with no scan going. Each title is tried a few times at most:
        some simply have no details at TMDb."""
        if self.emby.scan_running():
            return
        now = time.time()
        todo = [i for i in self.emby.missing_details(self.DETAILS_DAYS)
                if tried.get(i, [0, 0])[0] < self.DETAILS_TRIES and now - tried.get(i, [0, 0])[1] > self.DETAILS_RETRY]
        for i in todo[:self.DETAILS_MAX]:
            self.emby.refresh(i)
            n = tried.get(i, [0, 0])[0] + 1
            tried[i] = [n, now]
        if todo:
            log.info("Emby: asked for details for %d new title(s) that had no description or poster",
                     min(len(todo), self.DETAILS_MAX))
        STATUS["emby_details"] = {"time": int(now), "asked": min(len(todo), self.DETAILS_MAX)}

    # Emby adds new titles in the background after it's told about them; give it this long before
    # posteroverlay lists them.
    POSTEROVERLAY_DELAY = 120

    def _after_sync(self, changes):
        if self.emby:
            self._notify_emby(changes)
        if self.cfg.posteroverlay_url and any(v == "Created" for v in changes.values()):
            time.sleep(self.POSTEROVERLAY_DELAY)
            self._start_posteroverlay()

    def _after_mount_change(self, old, new):
        """Emby libraries playing from the mount get told what changed in it (a FUSE mount
        sends no change notifications); without .strm files, posteroverlay is started from here."""
        try:
            changes = mount_changes(old, new)
        except Exception as e:
            log.warning("Emby: couldn't work out the mount's changed folders: %s", e)
            return
        if not changes:
            return
        if self.emby and self.cfg.emby_mount_path:
            try:
                STATUS["emby_mount"] = self.emby.notify(changes, base=self.cfg.emby_mount_path)
            except Exception as e:
                log.warning("Emby: couldn't report the mount's changed folders: %s", scrub(e))
                STATUS["emby_mount"] = {"time": int(time.time()), "error": scrub(e)}
        if not self.strm and self.cfg.posteroverlay_url and "Created" in changes.values():
            time.sleep(self.POSTEROVERLAY_DELAY)
            self._start_posteroverlay()

    def _start_posteroverlay(self):
        url = self.cfg.posteroverlay_url + "/api/jobs/overlays"
        params = {"server": self.cfg.posteroverlay_server} if self.cfg.posteroverlay_server else None
        try:
            r = requests.post(url, params=params, timeout=30)
            r.raise_for_status()
            started = bool((r.json() or {}).get("started"))
        except Exception as e:
            log.warning("posteroverlay: couldn't start a run for the new titles: %s", scrub(e))
            STATUS["posteroverlay"] = {"time": int(time.time()), "error": scrub(e)}
            return
        if started:
            log.info("posteroverlay: started a run for the new titles' posters")
        else:
            log.info("posteroverlay: a run is already going; the new titles are picked up by the next one")
        STATUS["posteroverlay"] = {"time": int(time.time()), "started": started}

    def _notify_emby(self, changes):
        try:
            STATUS["emby"] = self.emby.notify(changes)
        except Exception as e:
            log.warning("Emby: couldn't report the changed folders: %s", scrub(e))
            STATUS["emby"] = {"time": int(time.time()), "error": scrub(e)}

    def _notify_plex(self, old, new):
        try:
            folders = changed_folders(old, new)
        except Exception as e:
            log.warning("Plex: couldn't work out the changed folders: %s", e)
            return
        if not folders:
            log.info("Plex: nothing changed in the mount, no scan needed")
            return
        try:
            res = self.plex.notify(folders)
            STATUS["plex"] = res
        except Exception as e:
            log.warning("Plex: scan request failed: %s", scrub(e))
            STATUS["plex"] = {"time": int(time.time()), "error": scrub(e)}

    def request_refresh(self):
        open(self.trigger_path, "w").close()

    # ---- provider login ----------------------------------------------------

    def check_login(self, url, user, password):
        """Ask the provider about an account. Returns a summary; never the password."""
        url = (url or "").strip().rstrip("/")
        if not (url and user and password):
            return {"ok": False, "error": "Enter the server address, username and password."}
        if not re.match(r"https?://", url):
            return {"ok": False, "error": "The server address should start with http:// or https://"}
        SECRETS[:] = sorted(set(SECRETS) | {x for x in (user, password) if len(x) >= 3},
                            key=len, reverse=True)
        try:
            r = requests.get(f"{url}/player_api.php",
                             params={"username": user, "password": password},
                             headers={"User-Agent": self.cfg.user_agent}, timeout=15)
        except requests.RequestException as e:
            return {"ok": False, "error": f"Couldn't reach the server: {scrub(e)}"}
        if r.status_code != 200:
            return {"ok": False, "error": f"The server answered HTTP {r.status_code}."}
        try:
            data = r.json()
        except ValueError:
            return {"ok": False, "error": "The server answered, but not like an Xtream panel. "
                                          "Check the address, including the port."}
        info = (data or {}).get("user_info") or {} if isinstance(data, dict) else {}
        if str(info.get("auth")) != "1":
            return {"ok": False, "error": "The provider rejected this username and password."}
        server = data.get("server_info") or {}

        def num(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
        return {"ok": True, "status": info.get("status"), "expires": num(info.get("exp_date")),
                "trial": str(info.get("is_trial")) == "1", "created": num(info.get("created_at")),
                "max_connections": num(info.get("max_connections")),
                "active_connections": num(info.get("active_cons")),
                "server_timezone": server.get("timezone"), "checked": int(time.time())}

    def account(self, fresh=False):
        """The current login's account details, cached for 10 minutes."""
        cached = getattr(self, "_account", None)
        if cached and not fresh and time.time() - cached["checked"] < 600:
            return cached
        if not self.cfg.has_login():
            res = {"ok": False, "error": "No provider login yet.", "checked": int(time.time())}
        else:
            res = self.check_login(self.cfg.url, self.cfg.user, self.cfg.password)
            res.setdefault("checked", int(time.time()))
        self._account = res
        return res

    def login_view(self):
        def source(k):
            return "page" if k in SETTINGS else ("env" if os.environ.get(k) else "none")
        return {"url": self.cfg.url, "user": self.cfg.user,
                "password_set": bool(self.cfg.password),
                "mount_user": self.cfg.mount_user,
                "mount_password_set": bool(self.cfg.mount_password),
                "sources": {k: source(k) for k in sorted(CREDENTIALS)}}

    def mount_account(self, fresh=False):
        """The mount account's details (when one is set), cached for 10 minutes."""
        c = self.cfg
        if not (c.mount_user and c.mount_password):
            return None
        cached = getattr(self, "_mount_account", None)
        if cached and not fresh and time.time() - cached["checked"] < 600 and cached.get("user") == c.mount_user:
            return cached
        res = dict(self.check_login(c.url, c.mount_user, c.mount_password), user=c.mount_user)
        res.setdefault("checked", int(time.time()))
        self._mount_account = res
        return res

    def connections(self):
        """Connections in use on each provider account and in total, checked at most once a minute."""
        cached = getattr(self, "_connections", None)
        if cached and time.time() - cached["checked"] < 60:
            return cached
        def part(acct):
            if not acct or not acct.get("ok"):
                return None
            return {"active": acct.get("active_connections") or 0, "max": acct.get("max_connections")}
        main = part(self.account(fresh=True)) if self.cfg.has_login() else None
        second = part(self.mount_account(fresh=True))
        parts = [x for x in (main, second) if x]
        res = {"main": main, "mount": second, "mount_set": bool(self.cfg.mount_user and self.cfg.mount_password),
               "active": sum(x["active"] for x in parts),
               "max": sum(x["max"] for x in parts) if parts and all(x["max"] for x in parts) else None,
               "checked": int(time.time())}
        self._connections = res
        return res

    def save_mount_login(self, user, password=None, force=False, clear=False):
        """Test and save the second account used for streaming through the mount.
        A blank password keeps the current one. Takes effect at once; .strm files don't change."""
        user = (user or "").strip()
        if clear or not user:
            result = {"ok": True}
            user, password = "", ""
        else:
            if user == self.cfg.user:
                return {"ok": False, "saved": False,
                        "error": "That's the main account. Enter a different account, or clear this to use the main one."}
            password = password or self.cfg.mount_password
            result = self.check_login(self.cfg.url, user, password)
            if not result["ok"] and not force:
                return dict(result, saved=False)
        load_settings()
        data = {k: v for k, v in SETTINGS.items() if k not in ("MOUNT_USER", "MOUNT_PASS")}
        if user:
            data.update(MOUNT_USER=user, MOUNT_PASS=password)
        elif os.environ.get("MOUNT_USER") or os.environ.get("MOUNT_PASS"):
            data.update(MOUNT_USER="", MOUNT_PASS="")  # override .env with "none"
        tmp = settings_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, settings_path())
        load_settings()
        changed = (user, password) != (self.cfg.mount_user, self.cfg.mount_password)
        self.cfg.mount_user, self.cfg.mount_password = user, password
        if changed:
            self.resolved.clear()  # remembered stream links belong to the previous account
            self.refused_on.clear()
            self._mount_account = None
            log.info("Mount account %s from the web page; streams now use %s",
                     "set" if user else "cleared", "the second account" if user else "the main account")
        return dict(result, saved=True, changed=changed)

    def save_login(self, url, user, password=None, force=False):
        """Test and save a provider login. A blank password keeps the current one."""
        url = (url or "").strip().rstrip("/")
        user = (user or "").strip()
        password = password or self.cfg.password
        result = self.check_login(url, user, password)
        if not result["ok"] and not force:
            return dict(result, saved=False)
        load_settings()
        data = dict(SETTINGS, XTREAM_URL=url, XTREAM_USER=user, XTREAM_PASS=password)
        tmp = settings_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, settings_path())
        load_settings()
        changed = (url, user, password) != (self.cfg.url, self.cfg.user, self.cfg.password)
        self.cfg.url, self.cfg.user, self.cfg.password = url, user, password
        self.resolved.clear()  # remembered stream links belong to the old login
        self._account = result if result["ok"] else None
        if changed:
            log.info("Provider login changed from the web page; refreshing")
            self.request_refresh()  # stream links in the folders include the login
        return dict(result, saved=True, refresh=changed)

    def accept_shrink(self):
        open(self.accept_path, "w").close()

    def catalog_summary(self):
        cat = self.catalog
        if not cat:
            return None
        if self._summary[0] is cat:
            return self._summary[1]
        counts = cat.get("counts") or {}
        if not counts.get("movie") and not counts.get("series"):
            counts = {"movie": dict(collections.Counter(str(m.get("category_id"))
                                                        for m in cat.get("movies", []))),
                      "series": dict(collections.Counter(str(s.get("category_id"))
                                                         for s in cat.get("series", [])))}
        summary = {
            "fetched": cat.get("fetched"),
            "movies": len(cat.get("movies", [])),
            "shows": len(cat.get("series", [])),
            "episodes": sum(episode_count(s) for s in cat.get("series", [])),
            "movie_folders": dict(collections.Counter(m.get("_folder") or "Movies"
                                                      for m in cat.get("movies", []))),
            "series_folders": dict(collections.Counter(s.get("_folder") or "TV"
                                                       for s in cat.get("series", []))),
            "counts": counts,
            "files": len(self.tree.files),
        }
        self._summary = (cat, summary)
        return summary

    def categories_view(self, live=False):
        cat = self.catalog or {}
        known = cat.get("categories") or {}
        names = known
        if live:
            names = {}
            for kind, action in (("movie", "get_vod_categories"),
                                 ("series", "get_series_categories")):
                names[kind] = {str(c["category_id"]): c.get("category_name", "")
                               for c in (self.xt.api(action) or [])}
        counts = (self.catalog_summary() or {}).get("counts") or {}
        out = {}
        for kind, wanted, exclude, folders in (
                ("movie", self.cfg.movie_cats, self.cfg.movie_exclude, self.cfg.movie_folders),
                ("series", self.cfg.series_cats, self.cfg.series_exclude, self.cfg.series_folders)):
            avail = [{"category_id": i, "category_name": n}
                     for i, n in (names.get(kind) or {}).items()]
            included = set(resolve_categories(wanted, avail, exclude, quiet=True))
            rows = [{"id": i, "name": n, "count": (counts.get(kind) or {}).get(i),
                     "included": i in included, "folder": folder_for(folders, i, n) or "",
                     "new": live and i not in (known.get(kind) or {})}
                    for i, n in (names.get(kind) or {}).items()]
            out[kind] = {"all": is_all(wanted), "rows": rows}
        return out

    # Settings that apply without restarting the container.
    HOT = ("movie_cats", "series_cats", "movie_exclude", "series_exclude", "movie_folders",
           "series_folders", "overrides", "refresh_hours", "shrink_guard", "shrink_guard_min",
           "movie_layout", "series_layout", "strip_prefix", "api_delay", "strm_nfo",
           "strm_nfo_lock", "movie_details", "movie_details_skip", "movie_artwork", "unavailable_retry", "redirect_ttl",
           "series_themes", "tmdb_key", "theme_lookups", "theme_retry_days",
           "posteroverlay_url", "posteroverlay_server",
           "read_ahead_mb", "read_ahead_start_mb", "read_ahead_disk_mb", "quick_stall", "reconnect_tries",
           "max_streams", "main_streams", "mount_streams", "account_order", "main_proxy", "mount_proxy", "proxy_min_mbps", "copy_limit_mbps", "emby_mount_path")
    # Changes to these start a .strm sync (no catalog refresh needed).
    THEME_SETTINGS = ("series_themes", "tmdb_key", "theme_lookups", "theme_retry_days")
    # Changes to these need a fresh catalog refresh to take effect.
    REFRESH = ("movie_cats", "series_cats", "movie_exclude", "series_exclude", "movie_folders",
               "series_folders", "overrides", "movie_layout", "series_layout", "strip_prefix",
               "strm_nfo", "strm_nfo_lock", "movie_details", "movie_details_skip", "movie_artwork")

    def save_settings(self, changes):
        """Save settings from the web page and apply what can be applied now.
        A value of None removes the setting, so .env (or the default) applies again."""
        load_settings()
        before = Config()
        data = dict(SETTINGS)
        for k, v in changes.items():
            if k not in EDITABLE:
                continue
            if v is None:
                data.pop(k, None)
            else:
                data[k] = str(v).strip()
        tmp = settings_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, settings_path())
        load_settings()
        new = Config()
        changed = [a for a in vars(new) if getattr(new, a) != getattr(before, a)]
        # Settings that only apply after a restart and differ from what's running.
        restart = [a for a in vars(new) if a not in self.HOT
                   and getattr(new, a) != getattr(self.cfg, a)]
        old_hours = self.cfg.refresh_hours
        for a in self.HOT:
            setattr(self.cfg, a, getattr(new, a))
        if self.cfg.refresh_hours != old_hours:
            self.reschedule = True
        if self.strm:
            self.strm.nfo, self.strm.lock_nfo = new.strm_nfo, new.strm_nfo_lock
            self.strm.movie_details, self.strm.artwork = new.movie_details, new.movie_artwork
            self.strm.strip_prefix = new.strip_prefix
            if not new.series_themes:
                self.strm.themes = None
            elif self.strm.themes is None:
                self.strm.themes = ThemeFinder(new)
            else:
                self.strm.themes.configure(new)
        logging.getLogger().setLevel(env("LOG_LEVEL", "INFO"))
        refresh = any(a in self.REFRESH for a in changed)
        if changed:
            log.info("Settings changed from the web page: %s", ", ".join(changed))
        if refresh:
            self.request_refresh()
        elif self.strm and self.tree.files and any(a in self.THEME_SETTINGS for a in changed):
            self.strm.sync_in_background(self.tree, self.is_unavailable)
        return {"changed": changed, "restart": restart, "refresh": refresh}

    # ---- persistence -----------------------------------------------------

    @staticmethod
    def _load_json(path, default):
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save_json(path, data):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)

    def _write_category_index(self, catalog, state):
        root = self.cfg.index_root or self.cfg.strm_dir
        if not root:
            return  # no .strm copy, so no paths a media server could match
        try:
            index = category_index(catalog, state, root)
            self._save_json(os.path.join(self.cfg.cache_dir, "categories.json"), index)
            if self.cfg.strm_dir:
                # A copy at the top of the .strm folder, so a media server that only maps
                # that folder can read it (e.g. /vod/categories.json). Libraries point at
                # the subfolders, so it isn't scanned as media.
                os.makedirs(self.cfg.strm_dir, exist_ok=True)
                self._save_json(os.path.join(self.cfg.strm_dir, "categories.json"), index)
        except Exception as e:
            log.warning("categories.json not written: %s", e)

    def _save_sizes_loop(self):
        while True:
            time.sleep(30)
            if self.sizes_dirty:
                with self.size_lock:
                    snapshot = dict(self.sizes)
                    self.sizes_dirty = False
                self._save_json(self.sizes_path, snapshot)
            if self.unavail_dirty:
                with self.size_lock:
                    snapshot = dict(self.unavailable)
                    self.unavail_dirty = False
                self._save_json(self.unavail_path, snapshot)

    def _wait(self, seconds):
        """Sleep until the next refresh is due, or until someone creates the
        trigger file (docker exec xtreamfs touch /config/refresh)."""
        end = time.time() + seconds
        while time.time() < end:
            if getattr(self, "reschedule", False):
                # The refresh interval changed: count it from the last refresh.
                self.reschedule = False
                if self.catalog and STATUS.get("next_at"):
                    end = max(time.time(), self.catalog.get("fetched", 0)
                              + self.cfg.refresh_hours * 3600)
                    STATUS["next_at"] = int(end)
                    log.info("Next refresh rescheduled for %s",
                             time.strftime("%Y-%m-%d %H:%M", time.localtime(end)))
            if os.path.exists(self.accept_path):
                log.info("accept-shrink found; refreshing now")
                return
            if os.path.exists(self.trigger_path):
                try:
                    os.remove(self.trigger_path)
                except OSError:
                    pass
                log.info("Manual refresh requested")
                return
            time.sleep(min(2, max(0, end - time.time())))

    def _fetch_details(self, catalog, tree):
        """Fetch movie details the cache is missing. On a big first run the .strm files
        are written first, so the library isn't held up for hours."""
        skipped = details_skipped(self.cfg, catalog)
        pending = sum(1 for m in catalog["movies"] if details_key(m) not in self.details and not skipped(m))
        if self.strm and pending > 500:
            self.strm.sync(tree, self.is_unavailable, download=False)
        try:
            fetch_movie_details(self.cfg, catalog, self.details,
                                lambda: self._save_json(self.details_path, self.details))
        except Exception as e:  # details are extra; the catalog itself is fine
            log.error("Movie details stopped: %s", scrub(e))
            self._save_json(self.details_path, self.details)

    def _shrink_problem(self, catalog):
        """Describe a suspicious drop in movies or shows, or return None.

        Only applies when the category settings are unchanged; a drop after you
        change categories yourself is expected."""
        old = self.catalog
        g = self.cfg.shrink_guard
        if g <= 0 or not old or old.get("cats") != catalog.get("cats"):
            return None
        issues = []
        for kind, key in (("movies", "movies"), ("shows", "series")):
            before, after = len(old.get(key) or []), len(catalog.get(key) or [])
            if before >= self.cfg.shrink_guard_min and after < before * (1 - g / 100):
                issues.append(f"{kind} would drop from {before} to {after} "
                              f"({100 - after * 100 // before}% fewer)")
        return "; ".join(issues) or None

    def _refresh_loop(self):
        if not self.catalog:
            delay = 0
        elif self.catalog.get("cats") != catalog_key(self.cfg):
            log.info("Category selection changed since last refresh")
            delay = 0
        else:
            delay = max(0, self.catalog.get("fetched", 0)
                        + self.cfg.refresh_hours * 3600 - time.time())
        while True:
            set_phase("idle")
            STATUS["next_at"] = int(time.time() + delay)
            self._wait(delay)
            STATUS.update(started=int(time.time()), next_at=None)
            if not self.cfg.has_login() or not (self.cfg.movie_cats or self.cfg.series_cats):
                missing = ("provider login" if not self.cfg.has_login() else "categories")
                log.warning("Not refreshing: no %s yet. Add it on the settings page "
                            "(port %s).", missing, os.environ.get("WEB_PORT", "8099"))
                STATUS["last"] = {"time": int(time.time()), "result": "waiting",
                                  "detail": f"Add your {missing} on the settings page."}
                delay = 24 * 3600  # until settings are saved, which triggers a refresh
                continue
            try:
                log.info("Refreshing catalog from provider")
                set_phase("categories")
                catalog = fetch_catalog(self.cfg, self.xt, self.catalog)
                problem = self._shrink_problem(catalog)
                if problem:
                    if os.path.exists(self.accept_path):
                        log.warning("Accepting the smaller catalog as requested: %s", problem)
                    else:
                        log.error("Keeping the previous catalog: %s. If the provider really "
                                  "removed these, accept it with: docker exec xtreamfs touch "
                                  "/config/accept-shrink", problem)
                        STATUS["shrink"] = problem
                        STATUS["last"] = {"time": int(time.time()), "result": "kept previous",
                                          "detail": problem}
                        delay = self.cfg.refresh_hours * 3600
                        continue
                STATUS["shrink"] = None
                if os.path.exists(self.accept_path):
                    try:
                        os.remove(self.accept_path)
                    except OSError:
                        pass
                set_phase("building")
                tree, state = build_tree(catalog, self.xt,
                                         self.cfg.strip_prefix, self.state,
                                         self.cfg.overrides, self.cfg.movie_layout,
                                         self.cfg.series_layout)
                with self.tree_lock:
                    old_tree, self.tree = self.tree, tree
                self.catalog, self.state = catalog, state
                if self.plex and old_tree.files:
                    threading.Thread(target=self._notify_plex, args=(old_tree, tree),
                                     daemon=True).start()
                if old_tree.files and (self.emby and self.cfg.emby_mount_path or
                                       not self.strm and self.cfg.posteroverlay_url):
                    threading.Thread(target=self._after_mount_change, args=(old_tree, tree),
                                     daemon=True).start()
                set_phase("saving")
                self._save_json(self.catalog_path, catalog)
                self._save_json(self.state_path, state)
                self._write_category_index(catalog, state)
                log.info("Catalog ready: %d files", len(tree.files))
                STATUS["last"] = {"time": int(time.time()), "result": "ok",
                                  "files": len(tree.files), "movies": len(catalog["movies"]),
                                  "shows": len(catalog["series"]),
                                  "seconds": int(time.time() - STATUS["started"])}
                if self.cfg.movie_details and catalog.get("movies"):
                    self._fetch_details(catalog, tree)
                if self.strm:
                    self.strm.sync_in_background(tree, self.is_unavailable)
                delay = self.cfg.refresh_hours * 3600
            except Exception as e:
                log.error("Catalog refresh failed: %s (retrying in 15 min)", e)
                STATUS["last"] = {"time": int(time.time()), "result": "failed", "detail": scrub(e)}
                delay = 900

    # ---- sizes -----------------------------------------------------------

    def mark_stalled(self, entry):
        self.stalled[entry.key] = time.time()
        self.stats.stall()
        log.info("The provider sends nothing for %s; it fails at once for the next %d hours",
                 entry.key, STALL_FOR // 3600)

    def is_stalled(self, entry):
        t = self.stalled.get(entry.key)
        if t and time.time() - t < STALL_FOR:
            return True
        if t:
            self.stalled.pop(entry.key, None)
        return False

    def avoid_account(self, entry, stream):
        """Make the next connection for this title go to the other account."""
        if len(self.pool.accounts()) > 1:
            self.refused_on[(entry.key, self.pool.account_of(stream))] = time.time()

    def is_unavailable(self, entry):
        u = self.unavailable.get(entry.key)
        return bool(u) and time.time() - u[1] < self.cfg.unavailable_retry

    def _size(self, entry):
        s = self.sizes.get(entry.key)
        if s:
            return s
        if self.is_unavailable(entry):
            return 0
        if time.time() - self.size_fail.get(entry.key, 0) < 3600:
            return 0
        size, status = self._probe_size(entry)
        with self.size_lock:
            if size:
                self.sizes[entry.key] = size
                self.sizes_dirty = True
                if self.unavailable.pop(entry.key, None):
                    self.unavail_dirty = True
            elif status in UNAVAILABLE:
                # The provider refuses this title. Hide it, and check again later.
                self.unavailable[entry.key] = [status, time.time()]
                self.unavail_dirty = True
            else:
                self.size_fail[entry.key] = time.time()
        return size

    def learn_size(self, entry, size):
        with self.size_lock:
            self.sizes[entry.key] = size
            self.sizes_dirty = True
            if self.unavailable.pop(entry.key, None):
                self.unavail_dirty = True

    def set_size(self, entry, size, old, count=True):
        """Correct a saved size that no longer matches the provider's file."""
        with self.size_lock:
            self.sizes[entry.key] = size
            self.sizes_dirty = True
        self.cache.drop(entry.key)
        if count:
            self.stats.size_fixed()
        log.info("Size of %s changed at the provider: %d -> %d bytes", entry.key, old, size)

    def reprobe_size(self, entry):
        size, _ = self._probe_size(entry)
        return size

    def stream_url(self, entry, account="mount"):
        """The provider URL for a title on one of the accounts: the entry's own (the main
        account), or the same title on the mount account when MOUNT_USER / MOUNT_PASS are set."""
        c = self.cfg
        if account == "main" or not (c.mount_user and c.mount_password):
            return entry.url
        old = f"/{c.user}/{c.password}/"
        if old not in entry.url:
            return entry.url
        return entry.url.replace(old, f"/{c.mount_user}/{c.mount_password}/", 1)

    def fetch(self, entry, byte_range, timeout, stream=None):
        """GET a byte range of a title from the provider, on the account the stream's
        connection is on (the pool picks it).

        When one account refuses a title (403/404/410) or says it's at its limit, the other
        account is tried. If that one serves it, the first was most likely at its limit (the
        provider uses the same codes): it's left alone briefly, and the title stays on the
        other account for a while.
        """
        pool = self.pool
        acct = pool.account_of(stream) if stream is not None else pool.accounts()[0]
        others = [a for a in pool.accounts() if a != acct]
        if others and time.time() - self.refused_on.get((entry.key, acct), 0) < MOVED_FOR:
            # A stream (not a pre-fetch) stuck on one account may take one of our non-player
            # connections on the other account; a player's read may not wait long.
            playing = getattr(stream, "ra", None) is not None
            swap = stream is not None and not getattr(stream, "background", False)
            if stream is None or pool.move(stream, others[0], timeout=5 if swap else 2, swap=swap):
                if stream is not None:
                    log.info("%s moved to the %s account (the %s account was stuck on it)",
                             entry.key, others[0], acct)
                acct, others = others[0], [acct]
            elif playing:
                log.warning("%s is stuck on the %s account and the %s account had no free "
                            "connection to move it to", entry.key, acct, others[0])
        r = self._get(entry, byte_range, timeout, acct)
        if r.status_code not in UNAVAILABLE and r.status_code not in LIMIT_REFUSED:
            return r
        limit = r.status_code in LIMIT_REFUSED
        if limit:
            pool.mark_full(acct)
            log.info("Provider says the %s account is at its connection limit (HTTP %s)",
                     acct, r.status_code)
        if not others:
            if not limit:
                self._refused_everywhere(entry, r.status_code)
            return r
        if stream is not None and not pool.move(stream, others[0], timeout=3):
            return r
        r2 = self._get(entry, byte_range, timeout, others[0])
        if r2.status_code in (200, 206):
            if not limit:
                pool.mark_full(acct, REFUSED_FULL_FOR)
            self.refused_on[(entry.key, acct)] = time.time()
            with self.stats.lock:
                self.stats.fallbacks.add(entry.key)
            r.close()
            return r2
        if not limit and r2.status_code in UNAVAILABLE:
            self._refused_everywhere(entry, r.status_code)
        r2.close()
        return r

    def _refused_everywhere(self, entry, status):
        """Every account refused this title. Unless an account is at (or near) its limit,
        where the provider uses the same codes, the title is gone or broken: hide it and
        fail opens at once, like titles refused when their size is first looked up
        (checked again after UNAVAILABLE_RETRY). Otherwise media scans open it again and
        again, each time costing a round of refused requests."""
        pool = self.pool
        now = time.time()
        for a in pool.accounts():
            if pool.full_until.get(a, 0) > now or pool._room(a, hard=True) < 0:
                return
        with self.size_lock:
            if entry.key in self.unavailable and now - self.unavailable[entry.key][1] < 60:
                return
            self.unavailable[entry.key] = [status, now]
            self.unavail_dirty = True
        log.debug("Every account refuses %s (HTTP %s); hidden until it's checked again",
                  entry.key, status)
        with self.stats.lock:
            self.stats.hidden += 1

    def _get(self, entry, byte_range, timeout, acct):
        """One ranged GET on one account. Xtream servers usually answer with a redirect to
        a tokenised URL on a streaming host; Plex opens each file several times while
        scanning it, so the final URL is remembered for a while (per account) and later
        requests go there directly. If it stops working (tokens expire), the original
        URL is used again."""
        headers = {"Range": byte_range}
        proxy = self._proxy(acct)
        proxies = {"http": proxy, "https": proxy} if proxy else None
        # Tokenised URLs can be tied to the address they were made for: one per route.
        rkey = (entry.key, acct, proxy or "")
        cached = self.resolved.get(rkey)
        if cached and time.time() - cached[1] < self.cfg.redirect_ttl:
            t0 = time.time()
            try:
                r = self.http.get(cached[0], stream=True, timeout=timeout, headers=headers,
                                  allow_redirects=False, proxies=proxies)
                if r.status_code in (200, 206):
                    self.stats.request(entry.key, time.time() - t0, False, True, r.status_code)
                    r.xt_proxy = proxy
                    return r
                r.close()
            except requests.exceptions.ProxyError:
                self._proxy_failed(proxy)
                return self._get(entry, byte_range, timeout, acct)
            except requests.RequestException:
                pass
            self.resolved.pop(rkey, None)
        t0 = time.time()
        try:
            r = self.http.get(self.stream_url(entry, acct), stream=True, timeout=timeout,
                              headers=headers, proxies=proxies)
        except requests.exceptions.ProxyError:
            # The VPN's proxy isn't answering: this account goes direct for a while.
            self._proxy_failed(proxy)
            return self._get(entry, byte_range, timeout, acct)
        except requests.RequestException as e:
            self.stats.error(entry.key, type(e).__name__)
            raise
        if r.status_code in (200, 206) and r.history:
            self.resolved[rkey] = (r.url, time.time())
        self.stats.request(entry.key, time.time() - t0, bool(r.history), False, r.status_code, acct)
        r.xt_proxy = proxy
        return r

    def _proxy_url(self, acct):
        proxy = self.cfg.main_proxy if acct == "main" else self.cfg.mount_proxy
        if proxy and "://" not in proxy:
            proxy = "http://" + proxy
        return proxy or ""

    def _proxy(self, acct):
        """The proxy this account's streaming goes through now, or "" for direct."""
        proxy = self._proxy_url(acct)
        if not proxy:
            return ""
        down = self.proxy_down.get(proxy)
        if down:
            if time.time() < down[0]:
                return ""
            with self.proxy_lock:
                self.proxy_down.pop(proxy, None)
                self.proxy_speed.pop(proxy, None)
            log.info("Trying the proxy %s again for the %s account", proxy, acct)
        return proxy

    def proxy_is_down(self, proxy):
        down = self.proxy_down.get(proxy) if proxy else None
        return bool(down) and time.time() < down[0]

    def proxy_read(self, proxy, nbytes, seconds):
        """A read through `proxy` brought `nbytes` after waiting `seconds`. Judges the
        proxy's speed over a window; one delivering too slowly is set aside for a while."""
        minimum = self.cfg.proxy_min_mbps
        if not proxy or not minimum:
            return
        now = time.time()
        with self.proxy_lock:
            w = self.proxy_speed.get(proxy)
            if w is None or now - w[0] > PROXY_SPEED_WINDOW:
                w = self.proxy_speed[proxy] = [now, 0, 0.0]
            w[1] += nbytes
            w[2] += seconds
            if w[2] < PROXY_SPEED_MIN_ACTIVE:
                return
            rate = w[1] / w[2] / 2**20
            del self.proxy_speed[proxy]
            if rate >= minimum or self.proxy_is_down(proxy):
                return
            self.proxy_down[proxy] = (now + PROXY_SLOW_RETRY, f"slow ({rate:.1f} MB/s)")
        log.warning("Proxy %s is delivering only %.1f MB/s (minimum %g); streaming goes direct "
                    "for %d minutes. Reconnecting the VPN may get a better server.",
                    proxy, rate, minimum, PROXY_SLOW_RETRY // 60)

    def route_view(self):
        """For the status page: how each account's streaming goes out now."""
        out, now = [], time.time()
        for a in self.pool.accounts():
            proxy = self._proxy_url(a)
            down = self.proxy_down.get(proxy) if proxy else None
            if not proxy:
                route = "direct"
            elif down and now < down[0]:
                route = "fallback"
            else:
                route = "proxy"
            out.append({"account": a, "route": route, "connections": self.pool._ours(a),
                        "retry_in": int(down[0] - now) if route == "fallback" else None,
                        "why": down[1] if route == "fallback" else None,
                        "exit": self._proxy_exit(proxy) if route == "proxy" else None})
        return out

    def _proxy_exit(self, proxy):
        """Where the proxy's traffic comes out (city, country), looked up now and then."""
        cached = self.proxy_exits.get(proxy)
        if cached and time.time() - cached[1] < PROXY_EXIT_TTL:
            return cached[0]
        self.proxy_exits[proxy] = (cached[0] if cached else None, time.time())  # one lookup at a time

        def look():
            try:
                r = requests.get("http://ip-api.com/json/?fields=status,city,regionName,countryCode",
                                 proxies={"http": proxy, "https": proxy}, timeout=8)
                j = r.json()
                where = ", ".join(x for x in (j.get("city"), j.get("countryCode")) if x) if j.get("status") == "success" else None
            except Exception:
                where = None
            self.proxy_exits[proxy] = (where, time.time())
        threading.Thread(target=look, daemon=True, name="proxy-exit").start()
        return cached[0] if cached else None

    def _proxy_failed(self, proxy):
        if not proxy:
            return
        if not self.proxy_is_down(proxy):
            log.warning("Proxy %s isn't answering; going direct for %d s", proxy, PROXY_RETRY)
        self.proxy_down[proxy] = (time.time() + PROXY_RETRY, "not answering")

    def _usage_loop(self):
        """Keep the pool told how many connections each account has in use, so connections
        used outside xtreamfs (other apps, Emby's .strm playback) are left room."""
        while True:
            try:
                if self.cfg.has_login():
                    a = self.account(fresh=True)
                    if a.get("ok"):
                        self.pool.set_usage("main", a.get("active_connections"), a.get("max_connections"))
                    m = self.mount_account(fresh=True) if "mount" in self.pool.accounts() else None
                    if m and m.get("ok"):
                        self.pool.set_usage("mount", m.get("active_connections"), m.get("max_connections"))
            except Exception as e:
                log.debug("Connection check failed: %s", scrub(e))
            time.sleep(USAGE_CHECK)

    def _idle_loop(self):
        while True:
            time.sleep(5)
            try:
                self.pool.close_idle()
            except Exception as e:
                log.debug("Idle check failed: %s", e)

    def _stats_loop(self):
        interval = self.cfg.stats_interval
        while interval > 0:
            time.sleep(interval)
            msg = self.stats.report(interval)
            if msg:
                log.info(msg)
                STATUS["provider"] = {"time": int(time.time()), "msg": msg}
            cutoff = time.time() - self.cfg.redirect_ttl
            for k, (_, t) in list(self.resolved.items()):
                if t < cutoff:
                    self.resolved.pop(k, None)
            for k, t in list(self.refused_on.items()):
                if time.time() - t > MOVED_FOR:
                    self.refused_on.pop(k, None)

    def _probe_size(self, entry):
        """Find the file size with a 1-byte range request (HEAD is often unsupported).
        Returns (size, HTTP status); size is 0 when it couldn't be found."""
        probe = Stream(self, entry, 0)
        if not self.pool.acquire(probe):
            return 0, None
        try:
            r = self.fetch(entry, "bytes=0-0", (15, 30), probe)
            try:
                cr = r.headers.get("Content-Range", "")
                m = re.search(r"/(\d+)$", cr)
                if r.status_code == 206 and m:
                    return int(m.group(1)), 206
                if r.status_code == 200:
                    return int(r.headers.get("Content-Length", 0)), 200
                if r.status_code in UNAVAILABLE:
                    log.debug("Size probe %s: HTTP %s (unavailable)", entry.key, r.status_code)
                else:
                    log.warning("Size probe %s: HTTP %s", entry.key, r.status_code)
                return 0, r.status_code
            finally:
                r.close()
        except Exception as e:
            log.warning("Size probe %s failed: %s", entry.key, e)
            return 0, None
        finally:
            self.pool.release(probe)

    # ---- FUSE ops ----------------------------------------------------------

    def getattr(self, path, fh=None):
        tree = self.tree
        if path in tree.dirs:
            t = max(tree.dir_mtime.get(path, self.start), self.touched.get(path, 0)) * NS
            return {"st_mode": stat.S_IFDIR | 0o555, "st_nlink": 2,
                    "st_mtime": t, "st_ctime": t, "st_atime": t}
        e = tree.files.get(path)
        if not e or self.is_unavailable(e):
            raise fuse.FuseOSError(ENOENT)
        size = self._size(e)
        if not size and self.is_unavailable(e):
            raise fuse.FuseOSError(ENOENT)
        return {"st_mode": stat.S_IFREG | 0o444, "st_nlink": 1,
                "st_size": size, "st_mtime": e.mtime * NS,
                "st_ctime": e.mtime * NS, "st_atime": e.mtime * NS}

    def touch(self, paths):
        """Show these folders, and the folders inside them, as modified now. Media servers that
        skip folders they think they've scanned (Plex does) then look inside them again.
        Paths are relative to the mount, e.g. "/TV/Show (2010) {tmdb-1}". Kept for TOUCH_FOR."""
        tree, now, n, missing = self.tree, time.time(), 0, []
        for p in paths:
            p = "/" + str(p).strip().strip("/")
            if p not in tree.dirs:
                missing.append(p)
                continue
            stack = [p]
            while stack:
                d = stack.pop()
                self.touched[d] = now
                n += 1
                for name in tree.dirs.get(d) or ():
                    sub = f"{d}/{name}"
                    if sub in tree.dirs:
                        stack.append(sub)
        for k in [k for k, v in self.touched.items() if now - v >= TOUCH_FOR]:
            self.touched.pop(k, None)
        self._save_json(self.touched_path, self.touched)
        log.info("Marked %d folders as modified (%d not found)", n, len(missing))
        return {"folders": n, "not_found": missing[:20], "not_found_count": len(missing)}

    def readdir(self, path, fh):
        tree = self.tree
        names = tree.dirs.get(path)
        if names is None:
            raise fuse.FuseOSError(ENOENT)
        base = "" if path == "/" else path
        shown = []
        for n in sorted(names):
            e = tree.files.get(f"{base}/{n}")
            if e is None or not self.is_unavailable(e):
                shown.append(n)
        return [".", "..", *shown]

    def open(self, path, flags):
        e = self.tree.files.get(path)
        if not e:
            raise fuse.FuseOSError(ENOENT)
        if self.is_stalled(e):
            self.stats.stall(skipped=True)
            raise fuse.FuseOSError(EIO)
        if self.is_unavailable(e):
            raise fuse.FuseOSError(ENOENT)
        size = self._size(e)
        if not size:
            raise fuse.FuseOSError(EIO)
        with self.fh_lock:
            fh = self.next_fh
            self.next_fh += 1
            self.handles[fh] = Stream(self, e, size)
        if self.prefetcher:
            self.prefetcher.on_open(path)
        return fh

    def read(self, path, size, offset, fh):
        s = self.handles.get(fh)
        if not s:
            raise fuse.FuseOSError(EIO)
        key = s.entry.key
        try:
            data = self.cache.get(key, offset, size, s.size)
            if data is not None:
                self.stats.mem_read()
                return data
            return s.read(size, offset)
        except OSError as e:
            raise fuse.FuseOSError(e.errno or EIO)

    def release(self, path, fh):
        s = self.handles.pop(fh, None)
        if s:
            s.close()
        return 0

    def statfs(self, path):
        return {"f_bsize": 131072, "f_frsize": 131072, "f_blocks": 1 << 30,
                "f_bfree": 0, "f_bavail": 0, "f_namemax": 255}


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def list_categories(cfg):
    if not cfg.has_login():
        sys.exit("Set XTREAM_URL, XTREAM_USER and XTREAM_PASS first")
    xt = Xtream(cfg)
    for label, action in (("MOVIE_CATEGORIES", "get_vod_categories"),
                          ("SERIES_CATEGORIES", "get_series_categories")):
        print(f"\n== {label} ==")
        for c in xt.api(action) or []:
            print(f"  {str(c['category_id']):>6}  {c.get('category_name')}")


class Redact(logging.Filter):
    """Keep provider credentials out of the logs."""

    def __init__(self, secrets):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 3]
        SECRETS[:] = sorted(set(SECRETS) | set(self.secrets), key=len, reverse=True)

    def filter(self, record):
        record.msg, record.args = scrub(record.getMessage()), None
        return True


def main():
    load_settings()
    fmt = "%(asctime)s %(levelname)s %(message)s"
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format=fmt)
    RING.setFormatter(logging.Formatter(fmt))
    logging.getLogger().addHandler(RING)
    cfg = Config()
    for h in logging.getLogger().handlers:
        h.addFilter(Redact([cfg.user, cfg.password, cfg.mount_user, cfg.mount_password]))
    if SETTINGS:
        log.info("Settings saved from the web page override .env for: %s",
                 ", ".join(sorted(SETTINGS)))
    if "--list-categories" in sys.argv:
        list_categories(cfg)
        return
    if not cfg.has_login():
        log.warning("No provider login yet: add it on the settings page")
    if not cfg.movie_cats and not cfg.series_cats:
        log.warning("No categories selected yet: choose them on the settings page, "
                    "or set MOVIE_CATEGORIES / SERIES_CATEGORIES")
    if not cfg.mount_enabled:
        log.info("Mount turned off (MOUNT=0): keeping the .strm copy in %s up to date",
                 cfg.strm_dir)
        XtreamFS(cfg)  # refreshes, .strm files and the web page run in background threads
        while True:
            time.sleep(3600)
    os.makedirs(cfg.mount, exist_ok=True)
    log.info("Mounting at %s (max %d provider connections%s)", cfg.mount, cfg.max_streams,
             ", main account first" if cfg.account_order == "main" and cfg.mount_user else "")
    if cfg.mount_user or cfg.mount_password:
        if not (cfg.mount_user and cfg.mount_password):
            log.warning("MOUNT_USER and MOUNT_PASS both need setting; streaming with the main account")
        elif cfg.mount_user == cfg.user:
            log.info("MOUNT_USER is the main account; nothing changes")
        else:
            log.info("Streaming through the mount on both provider accounts, %s first; "
                     ".strm files keep the main account",
                     "the main account" if cfg.account_order == "main" else "the second account (MOUNT_USER)")
    fuse.FUSE(XtreamFS(cfg), cfg.mount, foreground=True, nothreads=False,
              allow_other=True, ro=True, attr_timeout=300, entry_timeout=300)


if __name__ == "__main__":
    main()
