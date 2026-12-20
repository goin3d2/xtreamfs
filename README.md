# xtreamfs

xtreamfs makes the video-on-demand (VOD) catalog from an Xtream Codes IPTV
provider appear as ordinary movie and TV files, so Plex can scan and play them
like local media. Plex can't read the `.strm` files most IPTV tools generate;
xtreamfs fills that gap.

```
mount/
  Movies/The Matrix (1999) {tmdb-603}/The Matrix (1999).mkv
  TV/Severance (2022) {tmdb-95396}/Season 01/Severance - S01E01.mp4
```

Nothing is downloaded. When Plex reads a file, xtreamfs streams that part of it
from the provider. It reads the catalog through the Xtream API with your
provider login, includes only the categories you choose, and re-checks for new
and removed titles every 12 hours by default.

## Setup on Unraid

Put these files in a folder on the server, shown below as `/path/to/xtreamfs`.
On Unraid, use a pool path such as `/mnt/<pool>/appdata/xtreamfs`, not
`/mnt/user/...`: the `mount` folder inside it has to be on a filesystem that can
share mounts with other containers. You also need the Compose Manager plugin or
another way to run `docker compose`. The `config` and `mount` folders are
created next to `docker-compose.yml`.

**1. Create the settings file.**

```bash
cd /path/to/xtreamfs
cp .env.example .env
nano .env        # fill in XTREAM_URL, XTREAM_USER, XTREAM_PASS
```

**2. Pick your categories.**

```bash
docker compose build
docker compose run --rm xtreamfs --list-categories
```

Put the IDs you want into `MOVIE_CATEGORIES` and `SERIES_CATEGORIES` in `.env`
(for example `MOVIE_CATEGORIES=10,14,22`), or use `all` to include every
category, including ones the provider adds later. Start small if you pick
individual IDs. You can add more later, from `.env` or from the Categories tab
of the [settings page](#settings-and-status-page).

**3. Start it.**

```bash
docker compose up -d
docker compose logs -f
```

The first start reads the catalog. Series take longer because each show needs
its own API call. You can follow it on the settings page at
`http://<server>:8099`. When you see `Catalog ready: N files`, check it from
the host:

```bash
ls /path/to/xtreamfs/fuse/vod/Movies | head
```

**4. Give Plex access.** In the Plex template, add a Path:

| Field | Value |
|---|---|
| Container Path | `/xtream` |
| Host Path | `/path/to/xtreamfs/fuse` (the folder *above* the mount) |
| Access Mode | **Read Only - Slave** |

Map the folder above the mount, not the mount itself, and use **Slave**. A
container attaches to whatever is mounted when it starts; when xtreamfs
restarts, its mount is replaced, and a container that mapped the mount itself
keeps the old, dead one until it's restarted too. Mapping the parent with Slave
lets the new mount appear inside the container by itself. Emby or Jellyfin
playing from the mount are set up the same way.

**5. Create the libraries.** Add a Movies library pointing at `/xtream/vod/Movies`
and a TV Shows library pointing at `/xtream/vod/TV`. Before the first scan, read
[Keeping the provider happy](#keeping-the-provider-happy): the first scan of a
big library takes a long time, and a few settings make it much lighter.

**6. Let xtreamfs tell Plex about new titles (recommended).** Plex's *Scan my
library automatically* never fires for a FUSE mount, so without this, new
titles only appear after a manual or scheduled scan. Add to `.env`, or set them
in the Plex section of the settings page:

```
PLEX_URL=http://<server>:32400
PLEX_TOKEN=<your Plex token>
PLEX_PATH=/xtream/vod
```

`PLEX_PATH` is the mount as Plex sees it: the Container Path from step 4 plus `/vod`. The token is `PlexOnlineToken`
in Plex's `Preferences.xml`. Restart xtreamfs; the log then shows a line like
`Plex: will scan changed folders in Movies (/xtream/vod/Movies), TV Shows (/xtream/vod/TV)`.
After every refresh, xtreamfs asks Plex to scan just the folders that changed.

### Making a media server look at folders again

Plex skips folders whose modified time hasn't changed since it last scanned them,
so a folder it once failed to read stays skipped. `POST /api/touch` with
`{"paths": ["/TV/Show (2010) {tmdb-1}", ...]}` (paths relative to the mount)
shows those folders, and the folders inside them, as modified now; Plex's next
scan of the library then looks inside them.

## Settings and status page

xtreamfs serves a page at `http://<server>:8099` with five tabs:

- **Status:** what a refresh is doing right now (reading categories,
  downloading episode lists with a progress bar and time left, building
  folders, writing `.strm` files), the last result, when the next refresh is
  due, title counts per folder, provider stats and any categories the provider
  added or removed. **Refresh now** starts a refresh; when the shrink guard
  holds one back, the page offers to accept the smaller catalog.
- **Categories:** every provider category with its title count, a tickbox to
  include it and a box to give it its own folder. **Check the provider for new
  categories** marks any new ones. **Save and refresh** applies the changes.
- **Settings:** everything else from `.env` apart from the provider login,
  with a note on where each value comes from.
- **Account:** your provider account's status, expiry date and connections in
  use, next to how many xtreamfs is allowed to use. Enter or change the server
  address, username and password here: **Test connection** checks them with
  the provider without saving, and **Save login** tests, saves and refreshes
  the catalog (every stream link includes the login). The saved password is
  never shown again.
- **Log:** the live log, with a filter. The provider login is masked.

You can also start with no login or categories in `.env` at all and set
everything up from the page.

Settings saved on the page go in `config/settings.json` (readable only by
root, since it can hold the login) and take priority over `.env`; **Reset** on a setting goes back to the `.env` value. Most changes
apply straight away. The ones marked *restart* (connection limit, user agent,
cache sizes, stats interval, pre-fetch and the Plex settings) need xtreamfs to
restart (`docker compose restart xtreamfs`), followed by a Plex restart so it
sees the mount again. Don't restart xtreamfs while Plex is scanning: Plex can
briefly see the files as missing, and with *Empty trash automatically after
every scan* on, it may remove them. Set `WEB_PASSWORD` to require a password, which is worth doing since
the page can change the login, or `WEB_PORT=0` to turn the page off.

## Keeping the provider happy

Plex opens every new file while scanning it. With a big catalog, that's a lot
of stream requests. To keep the load down:

- **In each of these libraries' Advanced settings:** turn off *Generate video
  preview thumbnails*, *Generate intro/credits markers*, and *Generate chapter
  thumbnails*. Also disable *Perform extensive media analysis during
  maintenance* under Settings → Scheduled Tasks.
- **Add categories a few at a time** rather than all at once. A first scan
  runs at roughly 30–60 episodes a minute, so a 100,000-episode library takes
  a day or two. Episodes appear in Plex as they're added.
- **Saving library settings mid-scan can fail** with *Your changes could not be
  saved*, because the scan keeps Plex's database busy. Cancel the scan, save,
  then start it again; it keeps what it already added.
- **Set `MAX_STREAMS`** to the most provider connections xtreamfs may use. Every
  30 seconds xtreamfs asks the provider how many connections each account has in
  use; the ones that aren't its own (live TV in another app, Emby playing `.strm`
  files) are left room, and if the provider still refuses a stream because an
  account is full, xtreamfs tries the other account. While a scan is running and
  someone is watching, they share the limit.
- **A second account for the mount.** If you have two accounts on the same
  provider, enter the second one under *Second account for the mount* on the
  Account page (or set `MOUNT_USER` and `MOUNT_PASS` in `.env`).
  The mount then streams on both accounts: `ACCOUNT_ORDER` picks the one new
  streams try first (`mount`, the default, or `main`), and when it's full the
  other is used. `MAX_STREAMS` is the total across both; `MAIN_STREAMS` and
  `MOUNT_STREAMS` cap each account (0 = the provider's limit for it). The catalog
  and the `.strm` files keep the main account, and switching the mount's account
  never rewrites a `.strm` file. When one account refuses a title (or says
  it's at its limit), the other is tried; if that one serves it, the first was
  most likely at its connection limit (providers use the same codes), so it's
  left alone for 30 seconds and the title stays on the other account for ten
  minutes. The log's provider line counts refusals per account.
- **File sizes are looked up once** with a 1-byte request and cached in
  `config/sizes.json`, so restarts and rescans don't repeat it. If the provider
  later replaces a file with a different one, the size the provider reports
  when the file is opened (or an HTTP 416 past its new end) corrects the saved
  size, and reads end there cleanly instead of waiting through reconnects.
- **Playback comes first.** When every provider connection is in use and a player
  needs one, xtreamfs takes it from a pre-fetch, then from a library scan's read
  (which reconnects when there's room), never from another player.
- **Stalls are noticed in 8 seconds.** A connection that sends nothing for 8
  seconds is reconnected; if the provider is stuck at the same spot again, the
  next try goes to the other account (when there is one).
- **Files the provider sends nothing for fail fast.** Some broken uploads
  accept the connection but never send a byte. xtreamfs tries once more (on
  the other account, if there is one), then fails the file and fails any open
  of it at once for the next six hours, so a scan doesn't wait a minute on
  each one every time.
- **Turn on pre-fetch for first scans** (`PREFETCH=5`). Plex analyses a show's
  episodes one at a time, and each one costs a couple of seconds of provider
  round trips. With pre-fetch on, opening an episode fetches the start and end
  of the next few (carrying on into the next season) in the background, using
  only connections nobody else needs, so Plex reads them from memory. It also
  checks each file's size on the way. It needs the memory cache (`CACHE_MB`)
  and is useful mainly while a big library is being scanned for the first time.

## Settings

All settings go in `.env`. See `.env.example` for the full list with notes.

| Variable | Default | Purpose |
|---|---|---|
| `XTREAM_URL` / `_USER` / `_PASS` | (required) | Provider login |
| `MOVIE_CATEGORIES` | (empty) | Movie category IDs or names, comma-separated, or `all` |
| `SERIES_CATEGORIES` | (empty) | Series category IDs or names, comma-separated, or `all` |
| `MOVIE_EXCLUDE` | (empty) | Movie categories to leave out of `all`, by ID or name |
| `SERIES_EXCLUDE` | (empty) | Series categories to leave out of `all`, by ID or name |
| `MOVIE_FOLDERS` | (empty) | Movie categories that get their own folder, e.g. `874=4K Movies` |
| `SERIES_FOLDERS` | (empty) | Series categories that get their own folder, e.g. `843=Anime` |
| `SERIES_OVERRIDES` | (empty) | Shows sent to a folder by TMDB ID, e.g. `31910,46260=Anime` |
| `MOVIE_OVERRIDES` | (empty) | Movies sent to a folder by TMDB ID |
| `MOVIE_CATEGORY_FOLDERS` | `0` | `1` puts each movie in a subfolder for its provider category: `Movies/<Category>/<Title (Year)>` |
| `SERIES_CATEGORY_FOLDERS` | `0` | `1` does the same for shows: `TV/<Category>/<Show (Year)>`. Each category folder must then be added to the TV library separately (see below) |
| `MOUNT` | `1` | `0` turns the FUSE mount off and writes only the `.strm` copy (Emby/Jellyfin without Plex) |
| `STRM_DIR` | (empty) | Folder that gets a `.strm` copy of the whole library, e.g. `/strm` |
| `EMBY_STRM_PATH` | `STRM_DIR` | The `.strm` folder as Emby sees it, used for paths in `categories.json` (see below) |
| `WEB_PORT` | `8099` | Port for the settings and status page (0 turns it off) |
| `WEB_PASSWORD` | (empty) | Password for the page |
| `STRM_NFO` | `0` | `1` also writes `.nfo` metadata files next to the `.strm` files |
| `STRM_NFO_LOCK` | `0` | `1` marks those `.nfo` files locked, so the server skips online lookups for them |
| `MOVIE_DETAILS` | `0` | `1` fetches each movie's full details from the provider (once, cached) and writes them into the movies' `.nfo` files. See [Full movie details](#full-movie-details-and-artwork) |
| `MOVIE_DETAILS_SKIP` | | Movie categories (IDs or names, comma-separated) whose films don't get full details |
| `MOVIE_ARTWORK` | `0` | `1` downloads each movie's poster and backdrop into its folder (`poster.jpg`, `fanart.jpg`) |
| `SERIES_THEMES` | `0` | `1` puts each show's theme song in its `.strm` folder as `theme.mp3`. See [Theme songs](#theme-songs) |
| `TMDB_API_KEY` | empty | TMDB v3 key or v4 read access token. Needed by `SERIES_THEMES` to find shows' TVDB ids |
| `THEME_LOOKUPS` | `500` | Shows looked up for a theme per sync |
| `THEME_RETRY_DAYS` | `30` | Days before a show with no theme is looked up again |
| `SHRINK_GUARD_PERCENT` | `25` | Keep the previous catalog if a refresh would remove more than this share of movies or shows (0 turns it off) |
| `MAX_STREAMS` | `1` | Most connections to the provider at once, across both accounts |
| `MOUNT_USER`, `MOUNT_PASS` | empty | Second account on the same provider for streaming through the mount; the catalog and `.strm` files keep `XTREAM_USER`. Also on the Account page |
| `ACCOUNT_ORDER` | `mount` | With a second account: which one new streams try first (`mount` or `main`); the other is used when it's full |
| `MAIN_STREAMS`, `MOUNT_STREAMS` | `0` | Most connections xtreamfs uses on each account (0 = the provider's limit for it) |
| `REFRESH_HOURS` | `12` | How often to re-read the catalog |
| `STRIP_PREFIX` | `1` | Remove tags like `EN - ` and `\|EN\|` from titles |
| `API_DELAY` | `0.3` | Seconds between catalog API calls |
| `USER_AGENT` | VLC | User agent sent to the provider |
| `REDIRECT_CACHE_MINUTES` | `20` | How long to reuse a title's streaming URL before asking the provider again |
| `STATS_INTERVAL` | `60` | Seconds between provider stats lines in the log (0 turns them off) |
| `UNAVAILABLE_RETRY_HOURS` | `24` | How long to hide a title the provider refuses (403/404) before checking it again |
| `CACHE_MB` | `256` | Memory for caching the start and end of recently read files (0 turns it off) |
| `CACHE_EDGE_MB` | `8` | How much of each file's start and end counts as cacheable |
| `PREFETCH` | `0` | When a file is opened, fetch the start and end of this many following files in the same show in the background (0 turns it off; 5 is a good value during a first scan) |
| `PREFETCH_HEAD_MB` | `3` | How much of each file's start to pre-fetch (at most `CACHE_EDGE_MB`) |
| `PREFETCH_TAIL_MB` | `1` | How much of each file's end to pre-fetch, where MKV and MP4 keep their index |
| `PREFETCH_WORKERS` | `2` | How many files are pre-fetched at once, each on a provider connection nobody else needs. Raise it (e.g. 4) when a fast first scan outruns the pre-fetch |
| `READ_AHEAD_MB` | `64` | While a file plays, keep this much downloaded ahead of the player on the same provider connection, so a slow or dropped connection doesn't stall playback (0 turns it off) |
| `READ_AHEAD_START_MB` | `16` | Start reading ahead only once a file has been read straight through this far, so scans and media analysis don't download more than they need |
| `MAIN_PROXY` | (empty) | Send the main account's streaming (the mount's downloads only) through an HTTP proxy, such as a VPN container's (gluetun: `http://<server-ip>:8888`). Empty = direct. If the proxy stops answering, the account goes direct for 2 minutes and then tries it again |
| `MOUNT_PROXY` | (empty) | The same for the second (`MOUNT_USER`) account. With one account direct and the other through a VPN, switching accounts on a stall also switches the route |
| `PROXY_MIN_MBPS` | `5` | If playback through a proxy averages less than this (MB/s, judged from the read-ahead of playing files only, counting only time spent actually downloading, over about a minute; scans and short reads are ignored), the proxy is set aside: streaming goes direct for 30 minutes, including what's already playing, then the proxy is tried again. Catches a VPN server that's connected but barely delivering. 0 = don't check |
| `COPY_LIMIT_MBPS` | `30` | A file read far faster than any video plays (over 40 MB/s, sustained for 15 s; for example copied over the network share) is treated as a copy. While anything is playing, a copy's download is held to this speed so the player gets the rest of the bandwidth; with nothing playing, copies run at full speed. The log says when a copy is held back and released. 0 = no limit |
| `READ_AHEAD_DISK_MB` | `4096` | While a file plays, keep this much downloaded ahead in a file on disk (`CACHE_DIR/readahead`), so minutes of even a 4K remux are buffered and a provider stall never reaches the player. Used when larger than `READ_AHEAD_MB`; the last 64 MB behind the player are kept too, for small rewinds. Falls back to memory when the disk has less than 10 GB free beyond it. Files are removed when playback stops (and at startup). 0 = memory only |
| `QUICK_STALL_SECONDS` | `3` | While a player is waiting, or less than 64 MB is buffered ahead, a provider connection that sends nothing this long is dropped and picked up again on the other account at once (twice in a row at most, then the usual wait). 0 = off |
| `RECONNECT_TRIES` | `5` | When a provider connection drops mid-file, reconnect this many times (waiting 1, 2, 4, 8, 15 s) before giving up |
| `PLEX_URL` | | Plex server address, e.g. `http://<server>:32400`. With `PLEX_TOKEN`, xtreamfs asks Plex to scan the folders each refresh changed |
| `PLEX_TOKEN` | | Plex token (`PlexOnlineToken` in Plex's `Preferences.xml`); masked in the logs |
| `PLEX_PATH` | the mount point | The mount's path as Plex sees it, e.g. `/xtream/vod` |
| `PLEX_SCAN_MAX` | `300` | If one refresh changes more folders than this in a Plex library, scan that library once instead of folder by folder |
| `EMBY_URL` | | Emby (or Jellyfin) server address, e.g. `http://<server>:8096`. With `EMBY_KEY`, xtreamfs tells Emby which `.strm` folders each sync added, changed or removed, so they appear without a full library scan |
| `EMBY_KEY` | | An Emby API key (Dashboard → Advanced → API Keys); masked in the logs |
| `EMBY_PATH` | `STRM_DIR` | The `.strm` folder's path as Emby sees it, e.g. `/vod` |
| `EMBY_MOUNT_PATH` | | For Emby libraries that play from the mount: the mount's path inside the Emby container, e.g. `/vodmount`. After each refresh xtreamfs tells Emby which of those folders changed (a FUSE mount sends no change notifications) |
| `EMBY_FILL_DETAILS` | `true` | Every 30 minutes, when Emby's library scan isn't running, ask Emby to refresh movies and shows added in the last week that still have no description or poster. Emby holds refreshes while a scan runs, so titles added during a long scan otherwise never get their details. Each title is tried at most three times, a day apart |
| `POSTEROVERLAY_URL` | | posteroverlay's address, e.g. `http://<server>:8095`. After a sync that added titles, xtreamfs starts a posteroverlay run two minutes later, so new titles get their poster without waiting for its schedule |
| `POSTEROVERLAY_SERVER` | | The posteroverlay server id to run (blank: all of them) |

## Category subfolders

With a large catalog, `MOVIE_CATEGORY_FOLDERS=1` splits Movies into one
subfolder per provider category:

```
Movies/Comedy/Airplane! (1980) {tmdb-813}/Airplane! (1980).mkv
Movies/4K Movies/Dune (2021) {tmdb-438631}/Dune (2021).mkv
```

Each title belongs to one provider category, so it appears in exactly one
subfolder. A title keeps its folder if the provider later moves it to another
category. Turning the setting on or off moves every movie once, so Plex
treats them as new and analyses them again; plan for a full Movies rescan.
Plex combines a 4K copy and a regular copy of the same film into one entry
even though they now sit in different subfolders.

`SERIES_CATEGORY_FOLDERS=1` does the same for shows:

```
TV/Comedy/Abbott Elementary (2021) {tmdb-125935}/Season 01/...
TV/4K Series/Shogun (2024) {tmdb-126308}/Season 01/...
```

It works the same way: a show stays in its folder if the provider moves it,
and turning the setting on or off moves every show once. Folders from
`SERIES_FOLDERS` and `SERIES_OVERRIDES` (Anime, say) stay flat.

**Don't point a TV library at `TV` with this on.** Plex, Emby and Jellyfin TV
libraries expect each folder directly under the library folder to be a show,
so they take `Drama`, `Comedy` and the other category folders for shows and
pile hundreds of real shows into each. To use it, add every category folder
(`TV/Drama`, `TV/Comedy`, ...) to the library separately, and add new ones when
the provider creates them. Otherwise leave it off. Movie libraries don't have
this problem.

## A .strm copy for Emby or Jellyfin

Set `STRM_DIR=/strm` and xtreamfs also writes a `.strm` file for every title
into the `strm` folder next to `docker-compose.yml`, in the same layout as the
mount (`strm/Movies/...`, `strm/TV/...`). Each file holds the title's stream
link. Point Emby or Jellyfin libraries at those folders: they read `.strm`
files without touching the provider, so scans are fast.

- These are ordinary files on disk, written after each catalog refresh. Only
  new or changed titles are written and removed ones are deleted, with dates
  kept stable, so the media server only rescans what changed.
- Titles the provider refuses are left out.
- Emby plays from the provider directly, so its streams don't count toward
  `MAX_STREAMS`. Each file contains the provider link, including your login.
- Media info (resolution, HDR) appears in Emby after a title is first played.

## Emby or Jellyfin only (no Plex)

If you don't use Plex, turn the mount off and let xtreamfs maintain just the
`.strm` copy. The container then needs no privileged mode, no FUSE and no
mount folder. Use `docker-compose.emby.yml` instead of `docker-compose.yml`:

```bash
docker compose -f docker-compose.emby.yml up -d
```

It sets `MOUNT=0` and maps only `config` and `strm`. Point Emby or Jellyfin
libraries at `strm/Movies`, `strm/TV` and any folders you add. Catalog
refreshes, folder mapping, `.nfo` files and the settings page all work as
usual; the streaming settings (connections, cache) only apply to the mount,
so the Settings tab leaves them out.

## Collections from provider categories

With `STRM_DIR` set, every catalog refresh also writes `categories.json` to `config/` and to the top of the `strm` folder. It lists each provider category and the titles in it, by `.strm` path and TMDB ID. A title listed in several categories appears in all of them. The [Emby Collections](https://github.com/goin3d2/EmbyCollections) plugin reads this file to build Emby collections from provider categories.

- In Emby Collections, set **xtreamfs data folder** to wherever Emby sees the `strm` folder (for example `/vod`), or its `config` folder if Emby maps that too.
- If Emby sees the `strm` folder at a different path than the container does (it usually does), set `EMBY_STRM_PATH` to Emby's path, for example `/mnt/xtreamfs/strm`. Titles are matched by exact path first, so this has to be right.

## Metadata files for faster Emby/Jellyfin scans

With `STRM_DIR` set, `STRM_NFO=1` also writes an `.nfo` file next to each
`.strm` file, plus a `tvshow.nfo` in each show folder, built from the
provider's catalog: titles, plots, genres, cast, ratings, air dates, runtimes,
TMDB IDs and artwork links. Emby and Jellyfin read these during a scan, so new
titles get their details without a lookup per title.

To get the speed-up, turn off the internet metadata downloaders (TheMovieDb,
TheTVDB) for the libraries that point at the `strm` folder; otherwise the
server still looks every title up online. You can still refresh any single
title from TMDB later. Leave *Save metadata as NFO* off in those libraries, so
the server doesn't overwrite these files.

If the strm folders share a library with your own media, turning the
downloaders off isn't an option. Set `STRM_NFO_LOCK=1` instead: each `.nfo`
gets `<lockdata>true</lockdata>`, which tells the server to treat the title as
locked and leave it alone, while your own titles keep using TMDB. To pull TMDB
details for a locked title, unlock it in its metadata editor and refresh it.

How complete the details are depends on the provider. For shows and episodes
it's usually good. For movies the catalog list only has the title, year, rating,
TMDB ID and poster; turn on `MOVIE_DETAILS` for the rest.

### Full movie details and artwork

`MOVIE_DETAILS=1` asks the provider for each movie's full record (`get_vod_info`):
plot, genres, director, cast, release date, runtime, rating, backdrop and trailer.
These go into the movie's `.nfo` (movies get one even with `STRM_NFO=0`).

- One request per film, two at a time with `API_DELAY` between them. Copies of
  the same film in several categories share one request.
- Details are cached in `movie_details.json`, so the first run is the long one
  (a few hours for 100,000 films) and later refreshes only fetch new movies.
  On a big first run the `.strm` files are written before the details start.
- A movie whose details fail is tried again after a week.
- `MOVIE_DETAILS_SKIP` lists movie categories, by ID or name, whose films are
  left out, for example a big category you'll rarely watch. A film that's also in
  a category you haven't skipped still gets its details. Skipped films keep the
  basic `.nfo` from the catalog list (title, year, rating, poster).

`MOVIE_ARTWORK=1` downloads each movie's poster and backdrop next to it as
`poster.jpg` and `fanart.jpg` (about 250 KB per movie), four at a time. Emby and
Jellyfin use local artwork instead of downloading their own. Images are only
downloaded once; turning the setting off deletes them.

Either way the details come from the provider, which mostly copies them from
TMDB. What it doesn't have: actor photos, age ratings, studios and collections.
Leave the `.nfo` files unlocked and the server still fills those in from TMDB at
its own pace; lock them and the movie scan makes no online requests at all.

### Theme songs

`SERIES_THEMES=1` (or **Theme songs** on the Settings tab, under Emby / Jellyfin,
with the TMDB key next to it) gives shows in the `.strm` copy a `theme.mp3`, which Emby and
Jellyfin play in the background while you browse the show. Themes come from
Plex's theme server, which keys them by TVDB id. The catalog only has TMDB ids,
so `TMDB_API_KEY` is needed to look up each show's TVDB id (once per show).

- Each sync looks up at most `THEME_LOOKUPS` shows (default 500), one at a time,
  so a big catalog is covered over several syncs.
- Results are kept in `themes.json`. A show whose theme was found isn't looked up
  again; one with no theme, or no TVDB id, is tried again after
  `THEME_RETRY_DAYS` (default 30).
- Plex covers well-known and older shows best. Expect roughly one show in five
  on a typical IPTV catalog.
- Files are 0.3 to 1.5 MB each. Turning the setting off deletes them, and
  removed shows lose theirs with the rest of their folder.
- If Plex's theme server turns requests away (HTTP 401/403 for 5 shows in a row),
  theme downloads pause for a day with one warning in the log, then are tried again.
  Themes already saved are kept, and the refused shows are asked again later.

The Plex mount doesn't need this: Plex fetches the same themes itself for shows
it matches.

## When the provider reorganizes its categories

Providers sometimes replace their categories, for example swapping
streaming-service categories for genre ones while keeping the same titles.
Three things help:

- **`MOVIE_CATEGORIES=all` / `SERIES_CATEGORIES=all`** include every category,
  so new and renumbered ones are picked up automatically. Use `MOVIE_EXCLUDE` /
  `SERIES_EXCLUDE` (IDs or names) for anything you don't want. Titles are
  matched by their stream ID, so a title that only moved to another category
  keeps its folder and Plex sees no change.
- **The log and the Status tab report category changes** at each refresh, e.g.
  `Provider removed movie categories: 798 Netflix` and
  `Provider added movie categories: 879 Action`.
- **The shrink guard.** If a refresh would remove more than
  `SHRINK_GUARD_PERCENT` (25%) of your movies or of your shows, and you
  haven't changed your category settings, xtreamfs keeps the previous catalog
  and logs an error explaining what would have gone. If the removal is
  genuine, accept it with **Accept the smaller catalog** on the Status tab or
  `docker exec xtreamfs touch /config/accept-shrink`; the next refresh starts
  right away and applies it.

## Separate folders for some categories

To give a category its own top-level folder, and so its own Plex library, map
it in `.env`:

```
SERIES_FOLDERS=843=Anime
MOVIE_FOLDERS=874=4K Movies,806=Anime Movies
```

That produces `/xtream/Anime`, `/xtream/4K Movies` and so on, next to `Movies`
and `TV`. You can use the category's name instead of its ID
(`SERIES_FOLDERS=Crunchyroll=Anime`), which keeps working if the provider
renumbers its categories. Mapped categories are included automatically, so they don't also
need to be in `MOVIE_CATEGORIES` / `SERIES_CATEGORIES`. When a title is in a
mapped category and in a regular one, it goes in the mapped folder only. Use a
different folder name for each mapping, and don't reuse `Movies` or `TV`.
After changing a mapping, run `docker compose up -d`. Titles move to their new
folder at the next refresh.

## Sending individual titles to a folder

When a provider files a show under a general category (Naruto under Hulu, say),
send it to a folder by its TMDB ID:

```
SERIES_OVERRIDES=46260,31910,70881,43168=Anime
MOVIE_OVERRIDES=128=Anime Movies
```

Separate IDs with commas. For more than one folder, separate the groups with
semicolons: `SERIES_OVERRIDES=31910,46260=Anime;1234,5678=Kids`. An override
beats both the category and `SERIES_FOLDERS`. The TMDB ID is in each folder's
name (`{tmdb-31910}`) or in the themoviedb.org URL. After editing, run
`docker compose up -d`. The titles move right away and Plex re-scans only
those titles.

## How it behaves

- **Naming:** titles become `Title (Year)`. When the provider supplies a TMDB
  ID, the folder gets a `{tmdb-…}` tag so Plex matches it exactly. When the
  provider lists the same movie twice, both files go in one folder and Plex
  shows them as two versions. Shows work the same way: when the provider lists a
  show more than once (a regular and a 4K copy, say), every copy goes in one
  folder and the extra copies' episodes are labelled, e.g.
  `Show - S01E01 - 4K` and `Show - S01E01 - 4K DV`.
- **Refreshing:** the catalog is re-read every `REFRESH_HOURS`, and right
  away whenever you change the categories (on the Categories tab, or in
  `.env` followed by a restart). To refresh now, press **Refresh now** on the
  Status tab or run `docker exec xtreamfs touch /config/refresh`. It starts
  within about 10 seconds. Then scan the library in Plex, or let xtreamfs do it
  (below).
- **Telling Plex what changed:** Plex's *Scan my library automatically* relies
  on change notifications, which a FUSE mount never sends, so new titles only
  show up after a scan. Set `PLEX_URL`, `PLEX_TOKEN` and `PLEX_PATH` (the mount's
  path inside the Plex container, e.g. `/xtream`) and, after each refresh, xtreamfs
  asks Plex to scan just the folders that changed: a new episode's season
  folder, a new show's or movie's folder, or a removed one. A library with more
  than `PLEX_SCAN_MAX` changed folders gets one full scan instead. On start, the
  log says which Plex libraries it found under `PLEX_PATH`. The token is
  `PlexOnlineToken` in Plex's `Preferences.xml`; it's masked in the logs.
- **Provider offline:** the last good catalog is kept in `config/catalog.json`,
  so the library stays in place, and playback works again once the provider is
  back.
- **Removed titles** disappear at the next refresh. Plex removes them on its
  next scan if *Empty trash automatically after every scan* is on. Otherwise,
  run Empty Trash yourself.
- **Logs** mask your username and password.

## Reading the stats line

Every minute with provider activity, the log shows a line like:

```
Provider, last 60s: 42 requests for 15 files | first byte avg 1.84s, p90 3.10s |
9 redirects followed, 33 redirect-cache hits | 220 MB read | 0 errors
```

- **files** per minute is roughly how fast a Plex scan is moving.
- **first byte** is how long the provider takes to start answering. This
  sets the speed limit for scans.
- **redirect-cache hits** are requests that skipped the provider's redirect.
- **reads served from memory** are repeat reads of a file's start or end that
  never reached the provider.
- **files pre-fetched** (with `PREFETCH` on) are files whose start and end were
  fetched ahead of Plex. During a scan, most requests should then be these, and
  *reads served from memory* should climb.
- **file sizes corrected** are files the provider replaced with a different
  size since xtreamfs first saw them.
- **files the provider sends nothing for** / **opens of those failed at once**
  are broken uploads that answer but never send data (see above).
- **unavailable at provider** are titles the provider refuses (403/404), usually
  broken uploads. A title every account refuses while playing or scanning is
  hidden the same way (*titles every account refuses hidden*), unless an account
  is at its limit. They're hidden from Plex and checked again daily; the list is
  in `config/unavailable.json`.
- **errors** above zero during a scan usually mean throttling or a connection
  limit. Lower the load or check `MAX_STREAMS`.

## Troubleshooting

- **Plex sees an empty folder:** check that the Plex path is set to Slave, then
  restart Plex.
- **New titles don't appear in Plex:** a FUSE mount can't notify Plex, so set
  up [step 6](#setup-on-unraid) (`PLEX_URL`, `PLEX_TOKEN`, `PLEX_PATH`), or turn
  on *Scan my library periodically* in Plex. Titles added while a long scan was
  already running are missed by that scan; run *Scan Library Files* once more.
- **`Plex: can't reach …`** in the log: check `PLEX_URL` from inside the
  container (`docker exec xtreamfs python3 -c "import requests;
  print(requests.get('http://<server>:32400/identity').status_code)"`), and
  the token.
- **`Plex: connected, but no library uses a folder under …`:** `PLEX_PATH`
  doesn't match the folders your Plex libraries use. Set it to the Container
  Path the Plex template gives the mount.
- **`HTTP 416` in the stats line:** the provider replaced some files with
  smaller ones. xtreamfs corrects each size the first time it hits one (*file
  sizes corrected*), so they stop on their own.
- **`Transport endpoint is not connected` on the host:** xtreamfs stopped
  uncleanly. Run `fusermount -uz /path/to/xtreamfs/fuse/vod`, then
  `docker compose up -d`.
- **`Category … not found`:** the name or ID doesn't match. Use the IDs from
  `--list-categories`.
- **Files show as 0 bytes or won't open:** the provider refused the size lookup.
  Look for `Size probe` lines in the logs. A 403 usually means the provider
  wants a different `USER_AGENT`, or your connection limit is in use.
