"""Run on Kubernetes: several Ollama nodes, behind a switch that's off by default."""
import http.server
import json
import threading
import time

import pytest


class FakeOllama:
    def __init__(self, models=("gemma3:12b", "qwen2.5:7b"), delay=0.0):
        self.hits = 0
        self.models = models
        self.delay = delay
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"models": [{"name": m} for m in outer.models]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
                outer.hits += 1
                time.sleep(outer.delay)
                msg = {"message": {"content": '{"ok": true}'}, "done": True}
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write((json.dumps(msg) + ("\n" if req.get("stream") else "")).encode())

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture()
def ollamas(monkeypatch):
    from jobfinder import ai

    main, a, b = FakeOllama(), FakeOllama(delay=0.3), FakeOllama(delay=0.3)
    monkeypatch.setenv("OLLAMA_URL", main.url)
    monkeypatch.setenv("OLLAMA_MODEL_WRITING", "gemma3:12b")
    monkeypatch.setenv("OLLAMA_MODEL_SORTING", "qwen2.5:7b")
    ai._down.clear(); ai._tags.clear(); ai._busy.clear()
    yield main, a, b
    for s in (main, a, b):
        s.stop()


def test_switch_off_uses_only_ollama_url(fresh_db, ollamas):
    from jobfinder import ai

    main, a, b = ollamas
    fresh_db.update_server_setting("ai", nodes=[a.url, b.url], k8s=False)      # nodes listed, box not ticked
    assert not ai.cluster_on() and ai.capacity() == 1
    for _ in range(3):
        ai.complete_json("hi", task="sorting")
    assert (main.hits, a.hits, b.hits) == (3, 0, 0)


def test_switch_on_spreads_and_fails_over(fresh_db, ollamas):
    from jobfinder import ai

    main, a, b = ollamas
    fresh_db.update_server_setting("ai", nodes=[a.url, b.url], k8s=True)
    assert ai.cluster_on() and ai.capacity() == 2
    from jobfinder import users
    me = users.current.get()

    def call():
        with users.use(me):
            ai.complete_json("hi", task="writing")
    threads = [threading.Thread(target=call) for _ in range(4)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert main.hits == 0 and a.hits == 2 and b.hits == 2             # least busy node each time
    b.stop()                                                           # a node goes away mid-shift
    ai._tags.clear()
    ai._tags[b.url] = (time.monotonic(), {"gemma3:12b"})               # still looks up from the cache...
    ai._busy[a.url] = 3                                                # ...and a looks busy, so b is picked first
    ai.complete_json("hi", task="writing")
    ai._busy[a.url] = 0
    assert a.hits == 3 and ai._down.get(b.url)                         # the call moved to a, and b rests
    assert [n["resting"] for n in ai.node_status()] == [False, True]


def test_no_nodes_falls_back_or_says_so(fresh_db, ollamas):
    from jobfinder import ai

    main, a, b = ollamas
    a.models = ("llama3.1:8b",); b.models = ()                         # neither has the writing model
    fresh_db.update_server_setting("ai", nodes=[a.url, b.url], k8s=True, fallback=True)
    ai.complete_json("hi", task="writing")
    assert main.hits == 1                                               # fell back to OLLAMA_URL
    fresh_db.update_server_setting("ai", fallback=False)
    with pytest.raises(RuntimeError, match="No Kubernetes node"):
        ai.complete_json("hi", task="writing")


def test_settings_page_and_form(admin_client, ollamas):
    main, a, b = ollamas
    page = admin_client.get("/settings").text
    assert "Run on Kubernetes" in page and "Until the box is ticked" in page
    admin_client.post("/settings/ai/cluster", data={"nodes": f"{a.url}\n{b.url.replace('http://', '')}", "fallback": "1"})
    page = admin_client.get("/settings").text
    assert "Off: 2 nodes listed, not used yet." in page and a.url in page
    admin_client.post("/settings/ai/cluster", data={"k8s": "1", "nodes": f"{a.url}\n{b.url}", "fallback": "1"})
    page = admin_client.get("/settings").text
    assert "writing up to <b>2</b> jobs at a time" in page


def test_preparation_runs_one_job_per_node(fresh_db, monkeypatch):
    from jobfinder import ai, documents, prep, users

    db = fresh_db
    p = documents.get_profile()
    p.update({"name": "Me", "experience": [{"title": "DevOps", "company": "Acme", "dates": "2019 - Present", "bullets": ["x"]}]})
    documents.save_profile(p)
    for jid, fit in (("a", 95), ("b", 90), ("c", 85)):
        db.execute("INSERT INTO jobs (id, title, company, company_slug, url, source, dedupe_key, fit, remote) "
                   "VALUES (%s,%s,'Co','co','https://x','LinkedIn',%s,%s,true)", (jid, f"Job {jid}", jid, fit))
    started = []

    def fake_start(job_id, kind, *a):              # writing that takes a while
        documents._tasks[(users.schema(), job_id, kind)] = {"state": "running"}
        started.append(job_id)
        return True
    monkeypatch.setattr(documents, "start", fake_start)
    prep.start_now()
    monkeypatch.setattr(ai, "capacity", lambda: 1)
    assert prep.tick() == ["a"]                     # one at a time without Kubernetes
    monkeypatch.setattr(ai, "capacity", lambda: 3)
    assert prep.tick() == ["b", "c"]                # three nodes: room for two more
    assert len(prep.status()["current"]) == 3
    prep.stop_now()
    documents._tasks.clear()
