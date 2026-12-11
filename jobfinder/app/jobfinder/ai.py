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
"""
from __future__ import annotations

import json
import os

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
    """This account's own picks from Settings -> AI ({"writing": "", "sorting": ""}; empty = server default)."""
    try:
        from . import db

        return db.get_setting("ai") or {}
    except Exception:
        return {}


def model_for(task: str) -> str:
    return (account_models().get(task) or "").strip() or server_model(task)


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
    if p == "ollama":
        url, model, headers, timeout = _ollama(task or ("writing" if long else "sorting"))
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
