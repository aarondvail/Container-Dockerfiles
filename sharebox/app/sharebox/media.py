"""Torrent creation/rewriting and release-name parsing."""
import hashlib
import io
import json
import os
import re
from collections import Counter

from guessit import guessit
from torf import Torrent

from . import config

# Newznab/Torznab categories
CATS = {
    "tv": {"base": 5000, "SD": 5030, "HD": 5040, "UHD": 5045},
    "movies": {"base": 2000, "SD": 2030, "HD": 2040, "UHD": 2045},
}
CAT_NAMES = {5000: "TV", 5030: "TV/SD", 5040: "TV/HD", 5045: "TV/UHD",
             2000: "Movies", 2030: "Movies/SD", 2040: "Movies/HD", 2045: "Movies/UHD"}


def norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def describe(path, root, kind):
    """Parse a media file into release metadata."""
    rel = os.path.relpath(path, root)
    g = guessit(rel, {"type": "episode" if kind == "tv" else "movie"})
    title = _first(g.get("title"))
    season = _first(g.get("season"))
    episode = _first(g.get("episode"))
    year = _first(g.get("year"))
    res = str(_first(g.get("screen_size")) or "")
    tier = "UHD" if res in ("2160p", "4320p") else "HD" if res in ("720p", "1080p", "1080i") else "SD"
    stem = os.path.splitext(os.path.basename(path))[0]
    release = stem
    # e.g. "Show/Season 01/S01E02 - Pilot.mkv": put the show name into the release title
    if title and norm(title) not in norm(stem):
        release = f"{title} - {stem}"
    return {
        "release": release, "title": title,
        "season": int(season) if isinstance(season, int) else None,
        "episode": int(episode) if isinstance(episode, int) else None,
        "year": int(year) if isinstance(year, int) else None,
        "resolution": res or None,
        "category": CATS[kind][tier],
    }


def describe_season(videos, root):
    """Release metadata for a season pack, or None if the folder doesn't hold
    exactly one show + one season (e.g. a show with no season folders)."""
    metas = [describe(v, root, "tv") for v in videos]
    titles = {norm(m["title"]) for m in metas}
    seasons = {m["season"] for m in metas}
    if len(titles) != 1 or not metas[0]["title"] or len(seasons) != 1 or None in seasons:
        return None
    title, season = metas[0]["title"], metas[0]["season"]
    resolutions = {m["resolution"] for m in metas}
    res = resolutions.pop() if len(resolutions) == 1 else None
    release = f"{title} S{season:02d}" + (f" {res}" if res else "")
    return {
        "release": release, "title": title, "season": season, "episode": None,
        "year": None, "resolution": res,
        "category": Counter(m["category"] for m in metas).most_common(1)[0][0],
    }


# ----------------------------------------------------------- file selection ---

def is_video(name):
    return name.lower().endswith(config.VIDEO_EXTS)


def is_junk(name):
    low = name.lower()
    return low.startswith(".") or low in config.JUNK_NAMES or low.endswith(config.JUNK_EXTS)


def skip_dir(name):
    return name.startswith(".") or name.lower() in config.SKIP_DIRS


def sidecars(video):
    """Files next to the video that are named after it:
    S01E02.nfo, S01E02.en.srt, S01E02-thumb.jpg, S01E02.en.forced.srt ...
    Other videos are never sidecars."""
    folder = os.path.dirname(video)
    stem = os.path.splitext(os.path.basename(video))[0]
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for name in names:
        path = os.path.join(folder, name)
        if path == video or is_junk(name) or is_video(name) or not name.startswith(stem):
            continue
        rest = name[len(stem):]
        if rest[:1] in (".", "-", "_", " ") and os.path.isfile(path):
            out.append(path)
    return sorted(out)


def folder_files(folder):
    """Every file under folder (recursively), minus junk."""
    out = []
    for dirpath, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not skip_dir(d))
        for name in sorted(files):
            if not is_junk(name):
                out.append(os.path.join(dirpath, name))
    return out


def fingerprint(base, stats):
    """Changes when any file is added, removed, resized or touched."""
    items = sorted((os.path.relpath(p, base), st.st_size, int(st.st_mtime)) for p, st in stats.items())
    return hashlib.sha1(json.dumps(items).encode()).hexdigest()


def safe_name(text):
    """Torrent name = folder name on the friend's side."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", text).strip(" .")
    return re.sub(r"\s{2,}", " ", name) or "sharebox"


# ---------------------------------------------------------------- torrents ---

def create_torrent(files, base, name, announce):
    """Private torrent. Returns (infohash, bytes).

    One file  -> single-file torrent of that file (same as before sidecars, so
                 existing torrents keep their infohash).
    Several   -> multi-file torrent named `name`, holding the files relative to
                 `base`. qBittorrent seeds it with save path = base and
                 contentLayout NoSubfolder, so nothing is moved or copied."""
    if len(files) == 1:
        t = Torrent(path=files[0], trackers=[announce], private=True,
                    created_by="sharebox", randomize_infohash=False)
    else:
        t = Torrent(path=base, trackers=[announce], private=True,
                    created_by="sharebox", randomize_infohash=False)
        t.filepaths = files
        t.name = safe_name(name)
    t.generate(threads=max(1, config.HASH_THREADS))
    buf = io.BytesIO()
    t.write_stream(buf)
    return t.infohash.lower(), buf.getvalue()


def with_announce(blob, announce):
    """Same torrent (same infohash) with a different announce URL."""
    t = Torrent.read_stream(io.BytesIO(blob), validate=False)
    t.trackers = [announce]
    buf = io.BytesIO()
    t.write_stream(buf, validate=False)
    return buf.getvalue()


def torrent_matches(blob, base, stats):
    """True if every file in a multi-file torrent still exists under base with
    the same size (files added since are fine)."""
    try:
        t = Torrent.read_stream(io.BytesIO(blob), validate=False)
        for f in t.files:
            rel = os.path.join(*f.parts[1:])          # drop the torrent name
            st = stats.get(os.path.join(base, rel))
            if st is None or st.st_size != f.size:
                return False
        return True
    except Exception:
        return False
