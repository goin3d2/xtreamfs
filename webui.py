"""Settings and status page for xtreamfs.

Serves one page (web.html) plus a small JSON API. Runs in a background thread
inside the xtreamfs process, so it sees live refresh progress and log lines.
The provider login is never shown or editable here.
"""

import base64
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import xtreamfs as xf

HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web.html")

# Settings shown on the Settings tab: (name, group, label, kind, default, help).
# Category selection and folders have their own tab.
FIELDS = [
    ("MOVIE_CATEGORY_FOLDERS", "Folders", "Movie category subfolders", "bool", "0",
     "Movies/<Category>/<Title>. Turning it on or off moves every movie once."),
    ("SERIES_CATEGORY_FOLDERS", "Folders", "TV category subfolders", "bool", "0",
     "TV/<Category>/<Show>. TV libraries then need each category folder added "
     "separately, so usually leave this off."),
    ("MOVIE_OVERRIDES", "Folders", "Movie overrides", "text", "",
     "Send movies to a folder by TMDB ID: 128,129=Anime Movies;1234=Kids"),
    ("SERIES_OVERRIDES", "Folders", "Show overrides", "text", "",
     "Send shows to a folder by TMDB ID: 46260,31910=Anime"),
    ("STRIP_PREFIX", "Folders", "Strip provider tags", "bool", "1",
     'Remove tags like "EN - " and "SUB:" from titles.'),
    ("REFRESH_HOURS", "Refresh", "Refresh every (hours)", "number", "12",
     "How often to re-read the catalog, counted from the last refresh."),
    ("API_DELAY", "Refresh", "Pause between API calls (seconds)", "number", "0.3",
     "Higher is gentler on the provider, but refreshes take longer."),
    ("SHRINK_GUARD_PERCENT", "Refresh", "Shrink guard (%)", "number", "25",
     "Keep the previous catalog if a refresh would remove more than this share "
     "of movies or shows. 0 turns it off."),
    ("SHRINK_GUARD_MIN", "Refresh", "Shrink guard minimum", "number", "50",
     "Ignore the guard for libraries smaller than this."),
    ("UNAVAILABLE_RETRY_HOURS", "Refresh", "Retry refused titles after (hours)", "number",
     "24", "Titles the provider refuses (403/404) stay hidden this long."),
    ("STRM_NFO", "Emby / Jellyfin", "Write .nfo files", "bool", "0",
     "Metadata files next to each .strm, from the provider's catalog."),
    ("STRM_NFO_LOCK", "Emby / Jellyfin", "Lock .nfo files", "bool", "0",
     "Tell the server to keep these details and skip online lookups."),
    ("MOVIE_DETAILS", "Emby / Jellyfin", "Full movie details", "bool", "0",
     "Ask the provider for each movie's plot, genres, cast, runtime and backdrop (one "
     "request per film, cached) and write them into the movies' .nfo files. The first "
     "run takes a few hours on a big catalog; later refreshes only fetch new movies."),
    ("MOVIE_DETAILS_SKIP", "Emby / Jellyfin", "Skip details for these categories", "text", "",
     "Movie categories (IDs or names, comma-separated) whose films don't get full details, "
     "e.g. 936 or Unlabeled Movies. A film also listed in another category still gets them."),
    ("MOVIE_ARTWORK", "Emby / Jellyfin", "Download movie artwork", "bool", "0",
     "Save each movie's poster and backdrop next to it (poster.jpg, fanart.jpg), so the "
     "server doesn't download them. About 250 KB per movie. Turning it off deletes them."),
    ("SERIES_THEMES", "Emby / Jellyfin", "Theme songs", "bool", "0",
     "Put each show's theme song in its .strm folder (theme.mp3, from Plex's theme "
     "server), so the server plays it while you browse. Needs a TMDB key. Most "
     "well-known shows have one; many IPTV-only titles don't. Turning it off deletes them."),
    ("TMDB_API_KEY", "Emby / Jellyfin", "TMDB API key", "secret", "",
     "TMDB v3 key or v4 read access token. Used to find each show's TVDB id (once per show)."),
    ("THEME_LOOKUPS", "Emby / Jellyfin", "Theme lookups per sync", "number", "500",
     "Shows checked for a theme each time the .strm copy syncs, so a big catalog is "
     "covered gradually."),
    ("THEME_RETRY_DAYS", "Emby / Jellyfin", "Look again for missing themes after (days)",
     "number", "30", "Shows with no theme, or no TVDB id, are checked again after this long."),
    ("MAX_STREAMS", "Streaming", "Max provider connections", "number", "1",
     "In total, across both accounts when a second one is set. Connections used outside "
     "xtreamfs (other apps, Emby playing .strm files) are counted from what the provider "
     "reports and left room."),
    ("ACCOUNT_ORDER", "Streaming", "Use which account first", "choice:main,mount", "mount",
     "With a second account set: the one new streams try first (mount = the second account). "
     "When it's full, the other is used."),
    ("MAIN_STREAMS", "Streaming", "Connections on the main account", "number", "0",
     "The most xtreamfs uses on the main account. 0 = the provider's limit for it."),
    ("MOUNT_STREAMS", "Streaming", "Connections on the second account", "number", "0",
     "The most xtreamfs uses on the second account. 0 = the provider's limit for it."),
    ("USER_AGENT", "Streaming", "User agent", "text", "VLC/3.0.20 LibVLC/3.0.20",
     "Some providers only accept known players."),
    ("REDIRECT_CACHE_MINUTES", "Streaming", "Reuse stream links for (minutes)", "number",
     "20", "How long to reuse a title's resolved streaming URL."),
    ("CACHE_MB", "Streaming", "Memory cache (MB)", "number", "256",
     "For the start and end of recently read files. 0 turns it off."),
    ("CACHE_EDGE_MB", "Streaming", "Cached edge size (MB)", "number", "8",
     "How much of each file's start and end counts as cacheable."),
    ("STATS_INTERVAL", "Streaming", "Stats line every (seconds)", "number", "60",
     "0 turns the provider stats line off."),
    ("READ_AHEAD_MB", "Streaming", "Read ahead during playback (MB)", "number", "64",
     "While a file plays, keep this much downloaded ahead of the player on the same "
     "connection, so a slow or dropped provider connection doesn't stall it. 0 = off."),
    ("READ_AHEAD_START_MB", "Streaming", "Start reading ahead after (MB)", "number", "16",
     "Only once a file has been read straight through this far, so scans and media "
     "analysis don't download more than they need."),
    ("MAIN_PROXY", "Streaming", "Main account through proxy", "text", "",
     "Send the main account's streaming through an HTTP proxy, such as a VPN container's "
     "(http://<server-ip>:8888). Empty = direct. If the proxy stops answering, the account "
     "goes direct for 2 minutes, then tries it again. Only the mount's downloads use it."),
    ("MOUNT_PROXY", "Streaming", "Second account through proxy", "text", "",
     "The same for the second (MOUNT_USER) account."),
    ("PROXY_MIN_MBPS", "Streaming", "Minimum VPN speed (MB/s)", "number", "5",
     "If playback through a proxy averages less than this while downloading (judged over "
     "about a minute), the proxy is set aside and streaming goes direct for 30 minutes, "
     "including what's playing. 0 = don't check."),
    ("COPY_LIMIT_MBPS", "Streaming", "Copy speed while something plays (MB/s)", "number", "30",
     "A file read far faster than any video plays (over 40 MB/s for 15 seconds, e.g. copied over "
     "the network share) is treated as a copy. While anything is playing, a copy downloads at most "
     "this fast, leaving the rest of the bandwidth to the player; with nothing playing it runs "
     "at full speed. 0 = no limit."),
    ("READ_AHEAD_DISK_MB", "Streaming", "Read ahead on disk during playback (MB)", "number", "4096",
     "While a file plays, keep this much downloaded ahead in a file on disk (CACHE_DIR/readahead), "
     "so minutes of even a 4K file are buffered and a provider stall never reaches the player. "
     "Used when larger than the read-ahead above; it falls back to memory when the disk is low "
     "on space. 0 = memory only."),
    ("QUICK_STALL_SECONDS", "Streaming", "Switch account after silence of (seconds)", "number", "3",
     "While a player is waiting (or little is buffered), a provider connection that sends nothing "
     "this long is dropped and picked up again on the other account at once. 0 = off."),
    ("RECONNECT_TRIES", "Streaming", "Reconnect attempts", "number", "5",
     "When a provider connection drops mid-file, reconnect this many times "
     "(waiting 1, 2, 4, 8, 15 s) before giving up."),
    ("PREFETCH", "Streaming", "Pre-fetch files ahead", "number", "0",
     "When a file is opened, fetch the start and end of this many following files in "
     "the same show, so Plex's analysis reads them from memory. 0 = off; 5 suits a "
     "first scan."),
    ("PREFETCH_HEAD_MB", "Streaming", "Pre-fetch start of each file (MB)", "number", "3",
     "At most the cached edge size."),
    ("PREFETCH_TAIL_MB", "Streaming", "Pre-fetch end of each file (MB)", "number", "1",
     "Where MKV and MP4 files keep their index."),
    ("PREFETCH_WORKERS", "Streaming", "Pre-fetch workers", "number", "2",
     "How many files are pre-fetched at once. Each uses a provider connection nobody else "
     "needs; more keeps up with a fast scan (4 suits a big first scan)."),
    ("PLEX_URL", "Plex", "Plex server address", "text", "",
     "e.g. http://<server>:32400. With a token, xtreamfs asks Plex to scan just the "
     "folders each refresh changed (the mount can't notify Plex itself)."),
    ("PLEX_TOKEN", "Plex", "Plex token", "secret", "",
     "Your X-Plex-Token (Plex's Preferences.xml, PlexOnlineToken)."),
    ("PLEX_PATH", "Plex", "Mount path in Plex", "text", "",
     "Where Plex sees the mount (the Container Path in the Plex template), e.g. /xtream. Blank means the same path as inside this container."),
    ("PLEX_SCAN_MAX", "Plex", "Scan a whole library above (folders)", "number", "300",
     "If one refresh changes more folders than this in a library, scan that library once instead."),
    ("EMBY_URL", "Emby", "Emby server address", "text", "",
     "e.g. http://<server>:8096. With an API key, xtreamfs tells Emby which .strm folders each "
     "refresh changed, so they show up without a full library scan."),
    ("EMBY_KEY", "Emby", "Emby API key", "secret", "",
     "From Emby's Dashboard → Advanced → API Keys."),
    ("EMBY_PATH", "Emby", ".strm folder path in Emby", "text", "",
     "Where Emby sees the .strm folder (the Container Path in the Emby template), e.g. /vod. Blank means the same path as here."),
    ("EMBY_MOUNT_PATH", "Emby", "Mount path in Emby", "text", "",
     "For Emby libraries that play from the mount: the mount's path inside the Emby container, "
     "e.g. /vodmount. xtreamfs then tells Emby what changed there after each refresh."),
    ("POSTEROVERLAY_URL", "posteroverlay", "posteroverlay address", "text", "",
     "e.g. http://<server>:8095. After a refresh that added titles, xtreamfs starts a posteroverlay run, "
     "so new titles get their poster within minutes."),
    ("POSTEROVERLAY_SERVER", "posteroverlay", "posteroverlay server id", "text", "",
     "Which posteroverlay server to run (its id, from posteroverlay's Servers page). Blank means all of them."),
    ("LOG_LEVEL", "Streaming", "Log level", "choice:DEBUG,INFO,WARNING,ERROR", "INFO", ""),
]
RESTART = {"USER_AGENT", "CACHE_MB", "CACHE_EDGE_MB", "STATS_INTERVAL",
           "PREFETCH", "PREFETCH_HEAD_MB", "PREFETCH_TAIL_MB", "PREFETCH_WORKERS",
           "PLEX_URL", "PLEX_TOKEN", "PLEX_PATH", "PLEX_SCAN_MAX", "EMBY_URL", "EMBY_KEY", "EMBY_PATH"}
# Settings that only affect streaming through the Plex mount.
MOUNT_ONLY = {"MAX_STREAMS", "REDIRECT_CACHE_MINUTES", "CACHE_MB", "CACHE_EDGE_MB",
              "READ_AHEAD_MB", "READ_AHEAD_START_MB", "READ_AHEAD_DISK_MB", "QUICK_STALL_SECONDS",
              "RECONNECT_TRIES", "ACCOUNT_ORDER", "MAIN_PROXY", "MOUNT_PROXY", "PROXY_MIN_MBPS", "COPY_LIMIT_MBPS", "MAIN_STREAMS", "MOUNT_STREAMS",
              "STATS_INTERVAL", "PREFETCH", "PREFETCH_HEAD_MB", "PREFETCH_TAIL_MB", "PREFETCH_WORKERS",
              "PLEX_URL", "PLEX_TOKEN", "PLEX_PATH", "PLEX_SCAN_MAX"}
CATEGORY_KEYS = {"MOVIE_CATEGORIES", "SERIES_CATEGORIES", "MOVIE_EXCLUDE", "SERIES_EXCLUDE",
                 "MOVIE_FOLDERS", "SERIES_FOLDERS"}


def settings_view(mount=True):
    xf.load_settings()
    out = []
    for name, group, label, kind, default, help_text in FIELDS:
        if name in xf.SETTINGS:
            value, source = xf.SETTINGS[name], "page"
        elif name in os.environ:
            value, source = os.environ[name], "env"
        else:
            value, source = default, "default"
        if not mount and name in MOUNT_ONLY:
            continue
        out.append({"name": name, "group": group, "label": label, "kind": kind,
                    "value": value, "source": source, "default": default,
                    "env": os.environ.get(name), "help": help_text,
                    "restart": name in RESTART})
    return out


def validate(changes):
    kinds = {f[0]: f[3] for f in FIELDS}
    clean = {}
    for k, v in changes.items():
        if k not in xf.EDITABLE:
            raise ValueError(f"{k} can't be changed here")
        if v is None:
            clean[k] = None
            continue
        v = str(v).strip()
        kind = kinds.get(k, "text")
        if kind == "number" and v:
            float(v)  # raises ValueError
        elif kind == "bool" and v not in ("0", "1"):
            raise ValueError(f"{k} must be 0 or 1")
        elif kind.startswith("choice:") and v not in kind[7:].split(","):
            raise ValueError(f"{k} must be one of {kind[7:]}")
        clean[k] = v
    return clean


def start(fs, port, password=""):
    class Handler(BaseHTTPRequestHandler):
        server_version = "xtreamfs"

        def log_message(self, *args):  # keep request noise out of the log
            pass

        def _authorized(self):
            if not password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    _, _, pw = base64.b64decode(h[6:]).decode().partition(":")
                    if hmac.compare_digest(pw, password):
                        return True
                except Exception:
                    pass
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="xtreamfs"')
            self.end_headers()
            return False

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def do_GET(self):
            if not self._authorized():
                return
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                if u.path in ("/", "/index.html"):
                    with open(HTML_PATH, "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if u.path == "/api/status":
                    return self._send(200, {
                        "now": int(time.time()), "status": xf.STATUS,
                        "catalog": fs.catalog_summary(), "started": fs.start,
                        "unavailable": len(fs.unavailable),
                        "strm_dir": fs.cfg.strm_dir,
                        "max_streams": fs.cfg.max_streams,
                        "pool": fs.pool.view(),
                        "routes": fs.route_view(),
                        "mount": fs.cfg.mount_enabled,
                        "overrides_from_page": sorted(xf.SETTINGS)})
                if u.path == "/api/log":
                    after = int((q.get("after") or ["0"])[0])
                    lines, last = xf.RING.since(after)
                    return self._send(200, {"last": last, "lines": lines})
                if u.path == "/api/settings":
                    return self._send(200, settings_view(fs.cfg.mount_enabled))
                if u.path == "/api/login":
                    return self._send(200, dict(fs.login_view(), protected=bool(password)))
                if u.path == "/api/account":
                    fresh = (q.get("fresh") or ["0"])[0] == "1"
                    return self._send(200, fs.account(fresh))
                if u.path == "/api/connections":
                    return self._send(200, fs.connections())
                if u.path == "/api/mount-account":
                    fresh = (q.get("fresh") or ["0"])[0] == "1"
                    return self._send(200, {"account": fs.mount_account(fresh)})
                if u.path == "/api/categories":
                    live = (q.get("live") or ["0"])[0] == "1"
                    return self._send(200, fs.categories_view(live))
                self._send(404, {"error": "not found"})
            except Exception as e:
                self._send(500, {"error": xf.scrub(e)})

        def do_POST(self):
            if not self._authorized():
                return
            u = urlparse(self.path)
            try:
                if u.path == "/api/refresh":
                    fs.request_refresh()
                    return self._send(200, {"ok": True})
                if u.path == "/api/touch":
                    paths = self._body().get("paths") or []
                    if not isinstance(paths, list):
                        raise ValueError("paths must be a list")
                    return self._send(200, fs.touch(paths))
                if u.path == "/api/accept-shrink":
                    fs.accept_shrink()
                    return self._send(200, {"ok": True})
                if u.path == "/api/settings":
                    return self._send(200, fs.save_settings(validate(self._body())))
                if u.path in ("/api/mount-login/test", "/api/mount-login"):
                    b = self._body()
                    user = str(b.get("user") or "")
                    pw = str(b.get("password") or "") or fs.cfg.mount_password
                    if u.path == "/api/mount-login/test":
                        if not user.strip():
                            return self._send(200, {"ok": False, "error": "Enter the second account's username."})
                        return self._send(200, fs.check_login(fs.cfg.url, user, pw))
                    return self._send(200, fs.save_mount_login(user, pw, bool(b.get("force")), bool(b.get("clear"))))
                if u.path in ("/api/login/test", "/api/login"):
                    b = self._body()
                    url, user = str(b.get("url") or ""), str(b.get("user") or "")
                    pw = str(b.get("password") or "") or fs.cfg.password
                    if u.path == "/api/login/test":
                        return self._send(200, fs.check_login(url, user, pw))
                    return self._send(200, fs.save_login(url, user, pw, bool(b.get("force"))))
                self._send(404, {"error": "not found"})
            except ValueError as e:
                self._send(400, {"error": xf.scrub(e)})
            except Exception as e:
                self._send(500, {"error": xf.scrub(e)})

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
