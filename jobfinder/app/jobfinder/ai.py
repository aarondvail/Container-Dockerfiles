"""The AI that sorts recruiter and employer replies: your Ollama server, or the Anthropic API.

  AI_PROVIDER     ollama | anthropic   (default: ollama when OLLAMA_URL is set, else anthropic when its key is set)
  OLLAMA_URL      e.g. http://127.0.0.1:11434   (with PgNetwork=host, 127.0.0.1 is the docker host)
  OLLAMA_MODEL    e.g. llama3.1:8b, qwen2.5:7b  (any model you've pulled; default llama3.1:8b)
  OLLAMA_MODEL_WRITING   model for tailoring résumés, cover letters and application answers (e.g. gemma3:12b)
  OLLAMA_MODEL_SORTING   model for reading and sorting recruiter / employer email (e.g. qwen2.5:7b)
                  Either falls back to OLLAMA_MODEL. Each account can also pick its own under Settings -> AI.
  OLLAMA_API_KEY  optional: sent as a Bearer token, for an Ollama behind an authenticating proxy
  OLLAMA_TIMEOUT  seconds per request for sorting email (default 120; the first call also loads the model)
  OLLAMA_GEN_TIMEOUT  seconds for writing a résumé, cover letter or answers (default 900)
  OLLAMA_NUM_CTX  context window in tokens (default 16384). Résumé prompts carry your whole profile plus the
                  posting; Ollama's own default (2048-4096) would silently cut them off.
  OLLAMA_NODES    optional: Ollama nodes for "Run on Kubernetes" (comma separated), if you'd rather set them here
                  than in Settings -> AI. Nothing uses them until that box is ticked.

Run on Kubernetes (Settings -> AI): with the box ticked and node addresses listed, every request goes to the least busy
node that answers and has the model, a node that stops answering is skipped for 5 minutes (the request moves to
another), and preparation writes as many jobs at once as there are working nodes. Unticked, only OLLAMA_URL is used.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import httpx

from .sources.base import log


def provider() -> str:
    p = (os.environ.get("AI_PROVIDER") or "").strip().lower()
    if p in ("ollama", "anthropic", "none"):
        return p
    if os.environ.get("OLLAMA_URL"):
        return "ollama"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "none"


TASKS = {"writing": "Writing résumés, cover letters and answers", "sorting": "Sorting recruiter and employer email"}


def server_model(task: str) -> str:
    """The model JobFinder.env sets for a task (before any account's own choice)."""
    return (os.environ.get(f"OLLAMA_MODEL_{task.upper()}") or os.environ.get("OLLAMA_MODEL") or "llama3.1:8b").strip()


def account_models() -> dict:
    """The server's AI settings from Settings -> AI, set by admins for everyone: models per task ("" = the
    JobFinder.env default) and the Kubernetes switch and nodes."""
    try:
        from . import db

        return db.get_server_setting("ai") or {}
    except Exception:
        return {}


def model_for(task: str) -> str:
    return (account_models().get(task) or "").strip() or server_model(task)


# ---- Run on Kubernetes: several Ollama nodes ------------------------------------------------------------------
NODE_DOWN_SECONDS = 300
_busy: dict[str, int] = {}          # node -> requests in flight
_down: dict[str, float] = {}        # node -> monotonic time it may be tried again
_tags: dict[str, tuple[float, set]] = {}   # node -> (when, models pulled), cached for a minute
_nodes_lock = threading.Lock()


def _clean(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    if url and url.count(":") == 1:          # no port: Ollama's own
        url += ":11434"
    return url


def cluster() -> dict:
    """This account's Kubernetes switch and node list (Settings -> AI)."""
    a = account_models()
    nodes = [_clean(n) for n in (a.get("nodes") or []) if _clean(n)]
    if not nodes:
        nodes = [_clean(n) for n in re.split(r"[,\s]+", os.environ.get("OLLAMA_NODES") or "") if _clean(n)]
    return {"on": bool(a.get("k8s")), "nodes": list(dict.fromkeys(nodes)), "fallback": a.get("fallback", True) is not False}


def cluster_on() -> bool:
    c = cluster()
    return provider() == "ollama" and c["on"] and bool(c["nodes"])


def _headers() -> dict:
    key = os.environ.get("OLLAMA_API_KEY")
    return {"Authorization": f"Bearer {key}"} if key else {}


def node_models(url: str, max_age: float = 60) -> set | None:
    """Models pulled on a node (cached a minute); None when it doesn't answer."""
    hit = _tags.get(url)
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    try:
        r = httpx.get(f"{url}/api/tags", headers=_headers(), timeout=4)
        r.raise_for_status()
        names = {m.get("name") for m in r.json().get("models", []) if m.get("name")}
    except Exception:
        names = None
    _tags[url] = (time.monotonic(), names)
    return names


def _has(names: set | None, model: str) -> bool:
    return bool(names) and (model in names or f"{model}:latest" in names)


def nodes_up(model: str | None = None) -> list[str]:
    """Nodes that answer (and have the model, when given), skipping ones that failed in the last 5 minutes."""
    now = time.monotonic()
    out = []
    for url in cluster()["nodes"]:
        if _down.get(url, 0) > now:
            continue
        names = node_models(url)
        if names is not None and (model is None or _has(names, model)):
            out.append(url)
    return out


def capacity() -> int:
    """How many documents can be written at once: one per working node on Kubernetes, else one."""
    if not cluster_on():
        return 1
    return max(1, len(nodes_up(model_for("writing")))) if cluster()["fallback"] else len(nodes_up(model_for("writing")))


def node_status() -> list[dict]:
    """For Settings -> AI: each node, whether it answers, and whether it has the writing model."""
    writing = model_for("writing")
    out = []
    for url in cluster()["nodes"]:
        names = node_models(url, max_age=10)
        out.append({"url": url, "up": names is not None, "has_model": _has(names, writing), "busy": _busy.get(url, 0),
                    "resting": _down.get(url, 0) > time.monotonic()})
    return out


def _take_node(model: str, exclude: set) -> str | None:
    with _nodes_lock:
        up = [u for u in nodes_up(model) if u not in exclude]
        if not up:
            return None
        url = min(up, key=lambda u: _busy.get(u, 0))
        _busy[url] = _busy.get(url, 0) + 1
        return url


def _give_back(url: str) -> None:
    with _nodes_lock:
        _busy[url] = max(0, _busy.get(url, 0) - 1)


def _ollama(task: str = "sorting") -> tuple[str, str, dict, float]:
    url = (os.environ.get("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    key = os.environ.get("OLLAMA_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return url, model_for(task), headers, float(os.environ.get("OLLAMA_TIMEOUT") or 120)


def pulled_models() -> list[str]:
    """Models on the Ollama server, for the Settings dropdowns ([] when it can't be reached)."""
    if provider() != "ollama":
        return []
    url, _, headers, _ = _ollama()
    try:
        r = httpx.get(f"{url}/api/tags", headers=headers, timeout=5)
        r.raise_for_status()
        return sorted(m["name"] for m in r.json().get("models", []) if m.get("name"))
    except Exception:
        return []


def describe() -> dict:
    """For the Settings page."""
    p = provider()
    if p == "ollama":
        url, model, _, _ = _ollama("sorting")
        writing = model_for("writing")
        return {"provider": p, "ready": True, "label": f"Ollama · {model}", "writing_label": f"Ollama · {writing}",
                "detail": url, "models": {"writing": writing, "sorting": model}}
    if p == "anthropic":
        ready = bool(os.environ.get("ANTHROPIC_API_KEY"))
        label = f"Anthropic · {os.environ.get('ANTHROPIC_MODEL') or 'claude-haiku-5-5'}"
        return {"provider": p, "ready": ready, "label": label, "writing_label": label,
                "detail": "" if ready else "ANTHROPIC_API_KEY isn't set", "models": {}}
    return {"provider": "none", "ready": False, "label": "no AI configured", "writing_label": "no AI configured",
            "detail": "set OLLAMA_URL in JobFinder.env", "models": {}}


def _parse(text: str) -> dict:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(text[text.find("{"): text.rfind("}") + 1])


def complete_json(prompt: str, max_tokens: int = 400, long: bool = False, task: str | None = None,
                  progress=None) -> dict:
    """Sends one prompt and returns the JSON object the model answers with. Raises on any failure.
    long=True is for writing documents: a longer timeout and a little creativity. task picks the model
    ("writing" or "sorting"; by default writing when long, else sorting). progress(text_so_far) is called about
    once a second while Ollama writes (streaming costs nothing extra)."""
    return _parse(_complete(prompt, max_tokens, as_json=True, long=long, task=task, progress=progress))


def complete_text(prompt: str, max_tokens: int = 1200, long: bool = True, task: str | None = None,
                  progress=None) -> str:
    """Sends one prompt and returns the plain-text answer."""
    return _complete(prompt, max_tokens, as_json=False, long=long, task=task, progress=progress).strip()


def _stream_ollama(url: str, headers: dict, timeout: float, body: dict, progress) -> str:
    """Reads Ollama's answer as it's written, reporting the text so far about once a second."""
    import time

    out, last = [], 0.0
    body = {**body, "stream": True}
    with httpx.stream("POST", f"{url}/api/chat", headers=headers, timeout=httpx.Timeout(timeout, read=timeout),
                      json=body) as r:
        if r.status_code == 404:
            r.read()
            if "not found" in r.text.lower():
                raise RuntimeError(f"Ollama doesn't have the model {body['model']}: run 'ollama pull {body['model']}' on the Ollama host")
        r.raise_for_status()
        for line in r.iter_lines():
            if not line.strip():
                continue
            part = json.loads(line)
            if part.get("error"):
                raise RuntimeError(f"Ollama: {part['error']}")
            out.append((part.get("message") or {}).get("content") or "")
            if time.monotonic() - last > 1.0:
                last = time.monotonic()
                try:
                    progress("".join(out))
                except Exception:
                    pass
            if part.get("done"):
                break
    return "".join(out)


def _complete(prompt: str, max_tokens: int, as_json: bool, long: bool, task: str | None = None, progress=None) -> str:
    p = provider()
    if p == "ollama" and cluster_on():
        return _complete_on_nodes(prompt, max_tokens, as_json, long, task, progress)
    return _complete_one(prompt, max_tokens, as_json, long, task, progress)


def _complete_on_nodes(prompt, max_tokens, as_json, long, task, progress) -> str:
    """Kubernetes: the least busy working node; if it stops answering, the next one (then OLLAMA_URL, if allowed)."""
    model = model_for(task or ("writing" if long else "sorting"))
    tried: set = set()
    while True:
        node = _take_node(model, tried)
        if node is None:
            if cluster()["fallback"]:
                return _complete_one(prompt, max_tokens, as_json, long, task, progress)
            raise RuntimeError(f"No Kubernetes node with {model} is answering (Settings -> AI), and falling back to "
                               "OLLAMA_URL is turned off.")
        tried.add(node)
        try:
            return _complete_one(prompt, max_tokens, as_json, long, task, progress, url=node)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as e:
            log.warning("Ollama node %s didn't answer (%s); resting it %d min", node, e.__class__.__name__,
                        NODE_DOWN_SECONDS // 60)
            _down[node] = time.monotonic() + NODE_DOWN_SECONDS
        finally:
            _give_back(node)


def _complete_one(prompt: str, max_tokens: int, as_json: bool, long: bool, task: str | None = None, progress=None,
                  url: str | None = None) -> str:
    p = provider()
    if p == "ollama":
        main_url, model, headers, timeout = _ollama(task or ("writing" if long else "sorting"))
        url = url or main_url
        if long:
            timeout = float(os.environ.get("OLLAMA_GEN_TIMEOUT") or 900)
        body = {"model": model, "stream": False,
                "options": {"temperature": 0.3 if long else 0, "num_predict": max_tokens,
                            "num_ctx": int(os.environ.get("OLLAMA_NUM_CTX") or 16384)},
                "messages": [{"role": "user", "content": prompt}]}
        if as_json:
            body["format"] = "json"
        if progress:
            return _stream_ollama(url, headers, timeout, body, progress)
        r = httpx.post(f"{url}/api/chat", headers=headers, timeout=timeout, json=body)
        if r.status_code == 404 and "not found" in r.text.lower():
            raise RuntimeError(f"Ollama doesn't have the model {model}: run 'ollama pull {model}' on the Ollama host")
        r.raise_for_status()
        return r.json()["message"]["content"]
    if p == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY isn't set")
        r = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": os.environ.get("ANTHROPIC_MODEL") or "claude-haiku-5-5", "max_tokens": max_tokens,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=300 if long else 60,
        )
        r.raise_for_status()
        return r.json()["content"][0]["text"]
    raise RuntimeError("No AI is configured (set OLLAMA_URL in JobFinder.env)")


def test(task: str = "sorting") -> tuple[bool, str]:
    """Checks the server answers, has the task's model, and returns JSON."""
    p = provider()
    name = model_for(task) if p == "ollama" else describe()["label"]
    try:
        if p == "ollama":
            url, model, headers, timeout = _ollama(task)
            try:
                tags = httpx.get(f"{url}/api/tags", headers=headers, timeout=10)
            except httpx.HTTPError as e:
                return False, f"Can't reach Ollama at {url} ({e.__class__.__name__}). Check OLLAMA_URL, and that Ollama " \
                              f"listens on an address this container can reach (OLLAMA_HOST=0.0.0.0 on the Ollama side)."
            tags.raise_for_status()
            names = {m.get("name") for m in tags.json().get("models", [])}
            if model not in names and f"{model}:latest" not in names:
                have = ", ".join(sorted(n for n in names if n)) or "none"
                return False, f"Ollama at {url} is up but doesn't have {model}. Pulled models: {have}."
        out = complete_json('Reply with JSON only: {"ok": true, "kind": "interview"}', max_tokens=40, task=task)
        return True, f"{TASKS.get(task, task)}: {name} answered {json.dumps(out)[:100]}"
    except Exception as e:
        log.warning("AI test failed: %s", e)
        return False, f"{TASKS.get(task, task)}: {name} failed: {e}"[:300]
