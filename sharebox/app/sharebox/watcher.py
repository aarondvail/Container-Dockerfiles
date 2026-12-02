"""Library watcher: new/changed media -> private torrent -> whitelisted -> seeding.
Removed/replaced media -> torrent removed from qBittorrent, whitelist and index.

Two kinds of torrent ("units"):
  item    one episode or movie: the video plus its sidecars (nfo, srt, jpg named
          after it). A movie alone in its own folder gets the whole folder.
  season  (TV, SEASON_PACKS) everything in a season folder: all episodes,
          their sidecars and the folder's own art/nfo.
A unit is rebuilt when any of its files is added, removed or changed (its
fingerprint changes), once it has settled."""
import fcntl
import logging
import os
import time
from dataclasses import dataclass, field

from . import config, db, media
from .clients import QBit, TrackerAPI

log = logging.getLogger("sharebox")


@dataclass
class Unit:
    key: str            # index key: the video path (item) or the folder path (season)
    unit: str           # item | season
    kind: str           # tv | movies
    root: str
    base: str           # folder the torrent's files are relative to
    files: list         # absolute paths, video first for items
    videos: list = field(default_factory=list)


def seeder_announce(conn):
    key = db.get_setting(conn, "seeder_key")
    return f"{config.SEEDER_ANNOUNCE_BASE}/announce/{key}"


def ensure_seeder_key(conn, tracker):
    if not db.get_setting(conn, "seeder_key"):
        db.set_setting(conn, "seeder_key", tracker.key_create())
        log.info("created tracker key for the seeder (qBittorrent)")


def _iter_media(root):
    """Main videos: no samples/trailers, nothing inside extras folders."""
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not media.skip_dir(d) and d.lower() not in config.EXTRAS_DIRS]
        for f in files:
            if f.startswith(".") or not media.is_video(f):
                continue
            if "sample" in f.lower() or "-trailer" in f.lower():
                continue
            yield os.path.join(dirpath, f)


def _units(kind, root):
    videos = sorted(_iter_media(root))
    by_dir = {}
    for v in videos:
        by_dir.setdefault(os.path.dirname(v), []).append(v)

    units = []
    for v in videos:
        folder = os.path.dirname(v)
        if not config.INCLUDE_SIDECARS:
            files = [v]
        elif kind == "movies" and folder != root and len(by_dir[folder]) == 1:
            # Movie in its own folder: the whole folder (poster, fanart, Subs/, extras)
            files = [v] + [p for p in media.folder_files(folder) if p != v]
        else:
            files = [v] + media.sidecars(v)
        units.append(Unit(v, "item", kind, root, folder, files, [v]))

    if kind == "tv" and config.SEASON_PACKS:
        for folder, vs in by_dir.items():
            if folder == root or len(vs) < config.SEASON_MIN_EPISODES:
                continue
            units.append(Unit(folder, "season", kind, root, folder, media.folder_files(folder), vs))
    return units


def _remove(conn, tracker, qbit, row, why):
    ih = row["infohash"]
    try:
        qbit.delete(ih)
    except Exception as e:
        log.warning("qBittorrent delete %s failed: %s", ih, e)
    try:
        tracker.whitelist_remove(ih)
    except Exception as e:
        log.warning("whitelist remove %s failed: %s", ih, e)
    with conn:
        conn.execute("DELETE FROM torrents WHERE infohash=?", (ih,))
    log.info("removed (%s): %s", why, row["release"])


def _stats(files):
    out = {}
    for p in files:
        try:
            out[p] = os.stat(p)
        except FileNotFoundError:
            continue
    return out


def _qbit_target(u, files):
    """Where qBittorrent finds the files: (savepath, contentLayout)."""
    if len(files) == 1:
        return os.path.dirname(files[0]), "Original"
    return u.base, "NoSubfolder"


def _share(conn, tracker, qbit, u, meta, stats, fp):
    files = list(stats)
    size = sum(st.st_size for st in stats.values())
    label = "season pack" if u.unit == "season" else f"{len(files)} file(s)"
    log.info("hashing: %s (%s, %.1f GB)", meta["release"], label, size / 1e9)
    ih, blob = media.create_torrent(files, u.base, meta["release"], seeder_announce(conn))
    # Files may have changed while hashing (e.g. still being written).
    if media.fingerprint(u.base, _stats(u.files)) != fp:
        log.info("changed while hashing, will retry: %s", u.key)
        return
    savepath, layout = _qbit_target(u, files)
    tracker.whitelist_add(ih)
    qbit.add(blob, savepath, meta["release"], layout)
    main = stats[u.videos[0]] if u.unit == "item" else max(stats.values(), key=lambda s: s.st_mtime)
    with conn:
        conn.execute("DELETE FROM torrents WHERE infohash=? OR path=?", (ih, u.key))
        conn.execute(
            "INSERT INTO torrents(infohash,path,root,kind,release,title,season,episode,year,"
            "resolution,category,size,mtime,added,torrent,unit,files,fingerprint,savepath,layout) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ih, u.key, u.root, u.kind, meta["release"], meta["title"], meta["season"],
             meta["episode"], meta["year"], meta["resolution"], meta["category"], size,
             main.st_mtime, int(time.time()), blob, u.unit, len(files), fp, savepath, layout))
    log.info("sharing: %s [%s] %s", meta["release"], media.CAT_NAMES[meta["category"]], ih)


def reconcile(conn, tracker, qbit):
    """Make sure everything in the index is whitelisted and seeding (e.g. after
    qBittorrent or the tracker lost state)."""
    have = qbit.hashes()
    rows = conn.execute("SELECT * FROM torrents").fetchall()
    for row in rows:
        try:
            tracker.whitelist_add(row["infohash"])
            if row["infohash"] not in have and os.path.exists(row["path"]):
                savepath = row["savepath"] or os.path.dirname(row["path"])
                qbit.add(row["torrent"], savepath, row["release"], row["layout"] or "Original")
                log.info("re-added to qBittorrent: %s", row["release"])
        except Exception as e:
            log.warning("reconcile %s: %s", row["release"], e)


def scan_once(tracker=None, qbit=None):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with open(os.path.join(config.DATA_DIR, "scan.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tracker = tracker or TrackerAPI()
        qbit = qbit or QBit()
        conn = db.connect()
        try:
            ensure_seeder_key(conn, tracker)
            since = 0.0
            if not config.SHARE_EXISTING:
                since = float(db.get_setting(conn, "share_since") or 0) or time.time()
                db.set_setting(conn, "share_since", since)
            known = {r["path"]: r for r in conn.execute("SELECT * FROM torrents")}
            seen, healthy_roots = set(), []
            now = time.time()
            for kind, root in config.SHARE_PATHS:
                # Guard: an unmounted/empty share must not wipe its torrents.
                if not os.path.isdir(root) or not os.listdir(root):
                    log.warning("share %s is missing or empty, skipping (no removals)", root)
                    continue
                healthy_roots.append(root)
                # Items first (what Sonarr/Radarr grab most), then season packs
                for u in sorted(_units(kind, root), key=lambda x: x.unit != "item"):
                    try:
                        _consider(conn, tracker, qbit, u, known.get(u.key), seen, since, now)
                    except Exception as e:
                        log.error("failed to share %s: %s", u.key, e)
            for key, row in known.items():
                if key in seen or row["root"] not in healthy_roots:
                    continue
                if row["unit"] == "season":
                    _remove(conn, tracker, qbit, row, "no longer a season folder")
                elif not os.path.exists(key):
                    _remove(conn, tracker, qbit, row, "file gone")
        finally:
            conn.close()


def _consider(conn, tracker, qbit, u, row, seen, since, now):
    stats = _stats(u.files)
    if not all(v in stats for v in u.videos):
        return                                       # vanished mid-scan
    meta = None
    if u.unit == "season":
        meta = media.describe_season(u.videos, u.root)
        if meta is None:
            return                                   # mixed shows/seasons: no pack
    seen.add(u.key)
    fp = media.fingerprint(u.base, stats)
    if row:
        if row["fingerprint"] == fp:
            return
        if row["fingerprint"] is None and u.unit == "item" and list(stats) == u.videos:
            # Indexed before sidecars existed: same single file -> same torrent.
            st = stats[u.videos[0]]
            if row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 1:
                with conn:
                    conn.execute("UPDATE torrents SET fingerprint=?, unit='item', files=1, "
                                 "savepath=?, layout='Original' WHERE infohash=?",
                                 (fp, os.path.dirname(u.videos[0]), row["infohash"]))
                return

    main = stats[u.videos[0]]
    if main.st_size < config.MIN_SIZE_MB * 1024 * 1024:
        return
    newest = max(st.st_mtime for st in stats.values())
    settle = config.SEASON_SETTLE_SECONDS if u.unit == "season" else config.SETTLE_SECONDS
    if now - newest < settle:
        # Not rebuilding yet. A season pack whose existing files were deleted
        # or replaced can't be seeded any more, so drop it now; one that only
        # gained files (a new episode) keeps seeding until the rebuild.
        if row and row["unit"] == "season" and not media.torrent_matches(row["torrent"], u.base, stats):
            _remove(conn, tracker, qbit, row, "files replaced, rebuilding when settled")
        return
    started = main.st_mtime if u.unit == "item" else newest
    if not row and started < since:
        return                                       # SHARE_EXISTING=false: only newer than first run
    if meta is None:
        meta = media.describe(u.videos[0], u.root, u.kind)
    if row:
        _remove(conn, tracker, qbit, row, "files changed")
    _share(conn, tracker, qbit, u, meta, stats, fp)


def run_forever():
    tracker, qbit = TrackerAPI(), QBit()
    # Wait for the tracker and qBittorrent to come up
    while True:
        try:
            conn = db.connect()
            ensure_seeder_key(conn, tracker)
            qbit.ensure_category()
            reconcile(conn, tracker, qbit)
            conn.close()
            break
        except Exception as e:
            log.warning("waiting for tracker/qBittorrent: %s", e)
            time.sleep(15)
    while True:
        try:
            scan_once(tracker, qbit)
        except Exception as e:
            log.error("scan failed: %s", e)
        time.sleep(config.SCAN_INTERVAL)
