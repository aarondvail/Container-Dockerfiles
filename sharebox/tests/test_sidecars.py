# Run: pip install fastapi uvicorn httpx torf guessit && python3 sharebox/tests/test_sidecars.py
"""Sidecars (nfo/srt/jpg), movie folders, season packs and the upgrade path
from an index made before them - against mock Torrust + qBittorrent APIs."""
import io, os, sys, time, threading, sqlite3, xml.etree.ElementTree as ET
import uvicorn, httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, Response
from torf import Torrent

T = "/tmp/sharebox-sidecars"
os.system(f"rm -rf {T}")
SEASON = f"{T}/media/tv/Severance/Season 01"
for d in (SEASON, f"{T}/media/movies/Dune (2021)/Subs", f"{T}/media/movies/Dune (2021)/Featurettes",
          f"{T}/media/tv/Loose Show", f"{T}/data"):
    os.makedirs(d, exist_ok=True)
OLD = time.time() - 3 * 86400


def mk(p, kb, age=OLD):
    with open(p, "wb") as f:
        f.write(os.urandom(1024) * kb)
    os.utime(p, (age, age))


E1 = f"{SEASON}/Severance.S01E01.Good.News.About.Hell.1080p.WEB-DL.mkv"
E2 = f"{SEASON}/Severance.S01E02.Half.Loop.1080p.WEB-DL.mkv"
mk(E1, 3000); mk(E2, 2500)
mk(E1[:-4] + ".nfo", 2); mk(E1[:-4] + ".en.srt", 40); mk(E1[:-4] + "-thumb.jpg", 80)
mk(f"{SEASON}/season01-poster.jpg", 120); mk(f"{SEASON}/Thumbs.db", 1)
DUNE = f"{T}/media/movies/Dune (2021)/Dune (2021) WEBDL-1080p.mkv"
mk(DUNE, 4000); mk(f"{T}/media/movies/Dune (2021)/poster.jpg", 200)
mk(f"{T}/media/movies/Dune (2021)/movie.nfo", 3); mk(f"{T}/media/movies/Dune (2021)/Subs/English.srt", 50)
mk(f"{T}/media/movies/Dune (2021)/Featurettes/Making Dune.mkv", 1500)
LOOSE = f"{T}/media/movies/Arrival (2016) Bluray-2160p.mkv"
mk(LOOSE, 3000); mk(LOOSE[:-4] + ".en.srt", 30); mk(f"{T}/media/movies/unrelated.nfo", 1)
mk(f"{T}/media/tv/Loose Show/Loose.Show.S02E05.720p.mkv", 2000)     # no sidecars

os.environ.update(SHAREBOX_DATA=f"{T}/data", SHARE_PATHS=f"tv={T}/media/tv;movies={T}/media/movies",
    TRACKER_API_URL="http://127.0.0.1:29212", TRACKER_HTTP_URL="http://127.0.0.1:29070",
    TRACKER_API_TOKEN="tok", QBIT_URL="http://127.0.0.1:29080", SEEDER_ANNOUNCE_BASE="http://127.0.0.1:29081",
    SEEDER_PUBLIC_IP="203.0.113.7", SHAREBOX_PUBLIC_URL="https://share.vail.test",
    TRACKER_PUBLIC_URL="https://tracker.vail.test", MIN_SIZE_MB="1", SETTLE_SECONDS="600",
    SEASON_SETTLE_SECONDS="604800", SHAREBOX_PORT="29090", ANNOUNCE_PROXY_PORT="29081")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

state = {"white": set(), "keys": set()}
trk = FastAPI()
@trk.post("/api/v1/whitelist/{ih}")
def wl_add(ih: str, token: str): state["white"].add(ih); return {"status": "ok"}
@trk.delete("/api/v1/whitelist/{ih}")
def wl_del(ih: str, token: str): state["white"].discard(ih); return {"status": "ok"}
@trk.post("/api/v1/keys")
def key_add(token: str):
    k = f"K{len(state['keys']):031d}"; state["keys"].add(k); return {"key": k, "valid_until": None}

q = {"torrents": {}, "deleted": [], "adds": 0}
qb = FastAPI()
@qb.post("/api/v2/torrents/createCategory")
def cat(): return PlainTextResponse("")
@qb.get("/api/v2/torrents/info")
def info(category: str): return [{"hash": h} for h in q["torrents"]]
@qb.post("/api/v2/torrents/add")
async def add(request: Request):
    form = await request.form(); data = await form["torrents"].read()
    t = Torrent.read_stream(io.BytesIO(data))
    q["adds"] += 1
    q["torrents"][t.infohash] = {"savepath": form["savepath"], "layout": form["contentLayout"],
                                 "name": t.name, "files": [str(f) for f in t.files], "private": t.private}
    return PlainTextResponse("Ok.")
@qb.post("/api/v2/torrents/delete")
async def delete(request: Request):
    form = await request.form(); q["deleted"].append(form["hashes"]); q["torrents"].pop(form["hashes"], None)
    return PlainTextResponse("")


def serve(app, port):
    s = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=s.run, daemon=True).start()
for app, port in ((trk, 29212), (qb, 29080)): serve(app, port)

from sharebox import watcher, db, web, cli, media, config
serve(web.api, 29090)
time.sleep(1.5)

ok = lambda c, m: print(("PASS " if c else "FAIL ") + m) or bool(c)
results = []
conn = db.connect()
rows = lambda: {r["path"]: r for r in conn.execute("SELECT * FROM torrents")}
qt = lambda ih: q["torrents"].get(ih, {})
names = lambda ih: sorted(os.path.basename(f) for f in qt(ih).get("files", []))

# ---- 1. first scan: items only (season folder is still inside SEASON_SETTLE)
watcher.scan_once()
r = rows()
e1 = r[E1]
results += [ok(names(e1["infohash"]) == sorted([os.path.basename(E1), os.path.basename(E1)[:-4] + ".nfo",
                                                os.path.basename(E1)[:-4] + ".en.srt", os.path.basename(E1)[:-4] + "-thumb.jpg"]),
               f"episode torrent = video + nfo + srt + thumb: {names(e1['infohash'])}")]
results += [ok(qt(e1["infohash"])["layout"] == "NoSubfolder" and qt(e1["infohash"])["savepath"] == SEASON,
               "episode multi-file: NoSubfolder, save path = season folder")]
results += [ok(qt(e1["infohash"])["name"] == e1["release"] and e1["files"] == 4, f"torrent name = release ({e1['release']})")]
e2 = r[E2]
results += [ok(qt(e2["infohash"])["layout"] == "Original" and len(qt(e2["infohash"])["files"]) == 1,
               "episode without sidecars stays single-file (Original)")]
d = r[DUNE]
results += [ok(names(d["infohash"]) == sorted(["Dune (2021) WEBDL-1080p.mkv", "poster.jpg", "movie.nfo",
                                               "English.srt", "Making Dune.mkv"]),
               f"movie in own folder = whole folder incl. Subs/ and Featurettes/: {names(d['infohash'])}")]
results += [ok(not any("Making Dune" in p for p in r), "featurette not shared as a movie of its own")]
results += [ok(any(f.endswith("/Subs/English.srt") for f in qt(d["infohash"])["files"]), "subfolder kept in torrent paths")]
lo = r[LOOSE]
results += [ok(names(lo["infohash"]) == sorted([os.path.basename(LOOSE), os.path.basename(LOOSE)[:-4] + ".en.srt"]),
               "loose movie: only files named after it (unrelated.nfo left out)")]
results += [ok(not any(p == SEASON for p in r), "no season pack while folder is inside SEASON_SETTLE")]
results += [ok(not any("Thumbs.db" in f for t in q["torrents"].values() for f in t["files"]), "junk files never included")]

# ---- 2. season pack once settled
os.environ["SEASON_SETTLE_SECONDS"] = "3600"; config.SEASON_SETTLE_SECONDS = 3600
watcher.scan_once()
r = rows()
s = r.get(SEASON)
results += [ok(s is not None and s["unit"] == "season", "season pack built after settling")]
results += [ok(s["release"] == "Severance S01 1080p" and s["season"] == 1 and s["episode"] is None,
               f"season release title: {s['release']}")]
results += [ok(names(s["infohash"]) == sorted(os.path.basename(p) for p in os.listdir(SEASON) if p != "Thumbs.db"),
               f"season pack = everything in the folder ({s['files']} files)")]
results += [ok(qt(s["infohash"])["layout"] == "NoSubfolder" and qt(s["infohash"])["savepath"] == SEASON, "season: NoSubfolder at season folder")]
results += [ok(not any(p == f"{T}/media/tv/Loose Show" for p in r), "single-episode folder: no season pack")]

c = httpx.Client(base_url="http://127.0.0.1:29090")
from argparse import Namespace
_o = sys.stdout; sys.stdout = io.StringIO(); cli.cmd_friend(Namespace(action="add", name="amy")); sys.stdout = _o
amy = conn.execute("SELECT apikey FROM friends WHERE name='amy'").fetchone()["apikey"]
ns = {"torznab": "http://torznab.com/schemas/2015/feed"}
def items(**p):
    p["apikey"] = amy
    return ET.fromstring(c.get("/api", params=p).content).findall("channel/item")
season_hits = items(t="tvsearch", q="severance", season="1")
pack = [i for i in season_hits if i.findtext("title") == "Severance S01 1080p"]
results += [ok(len(season_hits) == 3 and len(pack) == 1, "season search returns 2 episodes + the pack")]
attrs = {a.get("name"): a.get("value") for a in pack[0].findall("torznab:attr", ns)}
results += [ok(attrs.get("files") == str(s["files"]) and "episode" not in attrs, f"pack attrs: files={attrs.get('files')}, no episode")]
results += [ok(len(items(t="tvsearch", q="severance", season="1", ep="1")) == 1, "episode search doesn't return the pack")]

# ---- 3. a subtitle arrives later -> episode rebuilt (after SETTLE), pack keeps seeding until its settle
old_e2 = e2["infohash"]; old_pack = s["infohash"]
mk(E2[:-4] + ".en.srt", 30, age=time.time())          # brand new
watcher.scan_once()
results += [ok(rows()[E2]["infohash"] == old_e2, "new subtitle: no rebuild before SETTLE_SECONDS")]
results += [ok(rows()[SEASON]["infohash"] == old_pack and old_pack in q["torrents"], "pack keeps seeding when files were only added")]
aged = time.time() - 7200; os.utime(E2[:-4] + ".en.srt", (aged, aged))
watcher.scan_once()
ne2 = rows()[E2]
results += [ok(ne2["infohash"] != old_e2 and old_e2 in q["deleted"] and old_e2 not in state["white"],
               "after settling: old episode torrent removed everywhere")]
results += [ok(ne2["files"] == 2 and qt(ne2["infohash"])["layout"] == "NoSubfolder", "new episode torrent includes the subtitle")]
np_ = rows()[SEASON]
results += [ok(np_["infohash"] != old_pack and np_["files"] == s["files"] + 1, "season pack rebuilt with the subtitle")]

# ---- 4. episode replaced (upgrade) -> pack dropped at once, rebuilt when settled
pack_ih = np_["infohash"]
mk(E2, 2600, age=time.time())                          # different size, new
watcher.scan_once()
results += [ok(pack_ih in q["deleted"] and SEASON not in rows(), "replaced episode: stale pack removed immediately")]
aged = time.time() - 7200
for p in os.listdir(SEASON): os.utime(os.path.join(SEASON, p), (aged, aged))
watcher.scan_once()
results += [ok(SEASON in rows() and rows()[SEASON]["infohash"] not in q["deleted"], "pack rebuilt after settling")]

# ---- 5. season folder down to 1 episode -> pack removed
pack_ih = rows()[SEASON]["infohash"]
os.remove(E2)
watcher.scan_once()
results += [ok(SEASON not in rows() and pack_ih in q["deleted"], "fewer than SEASON_MIN_EPISODES -> pack removed")]
results += [ok(E2 not in rows(), "deleted episode removed")]

# ---- 6. reconcile re-adds with the right layout
q["torrents"].clear(); watcher.reconcile(conn, watcher.TrackerAPI(), watcher.QBit())
results += [ok(qt(rows()[DUNE]["infohash"]).get("layout") == "NoSubfolder"
               and qt(rows()[DUNE]["infohash"]).get("savepath") == os.path.dirname(DUNE),
               "reconcile re-adds multi-file torrents with NoSubfolder + folder save path")]

# ---- 7. upgrade from an index made before sidecars: no re-hash for plain files
conn.close()
U = f"{T}/upgrade"; os.makedirs(f"{U}/tv/Old Show/Season 03", exist_ok=True); os.makedirs(f"{U}/data", exist_ok=True)
plain = f"{U}/tv/Old Show/Season 03/Old.Show.S03E01.720p.mkv"; mk(plain, 2000)
withsub = f"{U}/tv/Old Show/Season 03/Old.Show.S03E02.720p.mkv"; mk(withsub, 2000); mk(withsub[:-4] + ".srt", 20)
old = sqlite3.connect(f"{U}/data/sharebox.db")
old.executescript("""CREATE TABLE settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE friends (name TEXT PRIMARY KEY, apikey TEXT UNIQUE NOT NULL, tracker_key TEXT NOT NULL, created INTEGER NOT NULL, last_seen INTEGER);
CREATE TABLE torrents (infohash TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, root TEXT NOT NULL, kind TEXT NOT NULL,
 release TEXT NOT NULL, title TEXT, season INTEGER, episode INTEGER, year INTEGER, resolution TEXT,
 category INTEGER NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, added INTEGER NOT NULL, torrent BLOB NOT NULL);""")
old.execute("INSERT INTO settings VALUES('seeder_key','K0000000000000000000000000000000')")
legacy = {}
for p in (plain, withsub):
    t = Torrent(path=p, trackers=["http://127.0.0.1:29081/announce/K0000000000000000000000000000000"],
                private=True, created_by="sharebox", randomize_infohash=False); t.generate()
    b = io.BytesIO(); t.write_stream(b); st = os.stat(p); legacy[p] = t.infohash.lower()
    old.execute("INSERT INTO torrents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t.infohash.lower(), p, f"{U}/tv", "tv", os.path.basename(p)[:-4], "Old Show", 3, None, None,
                 "720p", 5040, st.st_size, st.st_mtime, int(time.time()), b.getvalue()))
old.commit(); old.close()
config.DATA_DIR = f"{U}/data"; config.DB_PATH = f"{U}/data/sharebox.db"
config.SHARE_PATHS = [("tv", f"{U}/tv")]; config.SEASON_PACKS = False
adds_before = q["adds"]
watcher.scan_once()
conn = db.connect(); r = {x["path"]: x for x in conn.execute("SELECT * FROM torrents")}
results += [ok(r[plain]["infohash"] == legacy[plain] and r[plain]["fingerprint"], "old single-file entry kept (same infohash), fingerprint recorded")]
results += [ok(r[withsub]["infohash"] != legacy[withsub] and r[withsub]["files"] == 2, "old entry with a subtitle next to it: rebuilt with it")]
results += [ok(q["adds"] - adds_before == 1, "only the changed one was re-hashed and added")]

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
