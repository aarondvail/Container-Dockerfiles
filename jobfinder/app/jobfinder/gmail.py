"""Read-only Gmail access (scope gmail.readonly). Nothing here can send, label, archive or delete."""
from __future__ import annotations

import base64
import collections
import datetime as dt
import email.utils
import os
import pathlib
import threading
import logging
import time

from .rules import html_to_text

log = logging.getLogger("jobfinder")

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def client_file() -> pathlib.Path:
    """The current account's OAuth client JSON."""
    from .users import data_dir

    return data_dir() / "gmail_credentials.json"


def token_file() -> pathlib.Path:
    from .users import data_dir

    return data_dir() / "gmail_token.json"


def has_client() -> bool:
    return client_file().exists()


def available() -> bool:
    return token_file().exists()


class GmailError(Exception):
    """A Gmail failure explained for people (no API addresses: Telegram turns those into links that only
    ever show Google's "Login Required" page when tapped, because the browser has no key)."""


RECONNECT = "Reconnect it under Settings → Gmail (Steps 2 and 3)."


def explain(e: Exception) -> str:
    """One readable line for a Gmail API or sign-in error."""
    import json

    name = e.__class__.__name__
    if name == "RefreshError" or "invalid_grant" in str(e):
        return ("Google ended Job Finder's Gmail access. That happens every 7 days while the Google Cloud app is "
                "External and in Testing (publish it, or use Internal), or after a password change or removed access. "
                + RECONNECT)
    status = getattr(getattr(e, "resp", None), "status", None)
    reason, message = "", ""
    content = getattr(e, "content", b"") or b""
    try:
        err = json.loads(content.decode("utf-8", "replace")).get("error", {})
        message = err.get("message", "")
        reason = ((err.get("errors") or [{}])[0].get("reason") or err.get("status") or "")
    except (ValueError, AttributeError):
        message = str(e)
    status = int(status) if status else None
    if status == 401:
        return f"Gmail didn't accept Job Finder's key ({message or reason}). " + RECONNECT
    if status == 403 and ("accessNotConfigured" in reason or "has not been used" in message or "disabled" in message):
        return ("The Gmail API is turned off in your Google Cloud project. Turn it on (Google Cloud → APIs & Services → "
                "Library → Gmail API → Enable), wait a few minutes, then run a scan.")
    if status == 403 and "insufficient" in (reason + message).lower():
        return "Job Finder's Gmail connection can't read mail. " + RECONNECT
    if status == 429 or "rateLimit" in reason:
        return "Gmail said to slow down (rate limit). The next scan picks up where this one stopped."
    if status and status >= 500:
        return f"Gmail had a problem on its side ({status}). The next scan tries again."
    return f"Gmail error {status or ''} {reason}: {message}".replace("  ", " ").strip()[:240]


def service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(token_file()), SCOPES)
    if not creds.valid and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception as e:
            raise GmailError(explain(e)) from e
        token_file().write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


# Google allows 15,000 quota units per user per minute; threads.list and threads.get cost 10 each.
# A first scan reads a week of mail and searches Sent for replies, which can pass that in seconds, so calls are
# paced to stay under GMAIL_UNITS_PER_MINUTE (default 6000, well under Google's limit).
# Google also enforces it as a moving average of 250 units per second, so short bursts are paced per second too.
UNITS_PER_MINUTE = max(500, int(os.environ.get("GMAIL_UNITS_PER_MINUTE", "6000") or 6000))
UNITS_PER_SECOND = max(20, int(os.environ.get("GMAIL_UNITS_PER_SECOND", "100") or 100))
RATE_LIMIT_WAITS = 3          # times to wait out a rate-limit answer (about a minute each) before giving up
_spent: collections.deque = collections.deque()       # (monotonic time, units)
_spent_lock = threading.Lock()


def _pace(units: int = 10) -> None:
    while True:
        with _spent_lock:
            t = time.monotonic()
            while _spent and t - _spent[0][0] > 60:
                _spent.popleft()
            used = sum(u for _, u in _spent)
            last_second = sum(u for ts, u in _spent if t - ts < 1)
            if used + units <= UNITS_PER_MINUTE and last_second + units <= UNITS_PER_SECOND:
                _spent.append((t, units))
                return
            if used + units > UNITS_PER_MINUTE:
                wait = 60 - (t - _spent[0][0]) + 0.05
            else:
                wait = 1 - (t - min(ts for ts, _ in _spent if t - ts < 1)) + 0.01
        time.sleep(min(max(wait, 0.02), 5))


def _rate_limited(e: Exception) -> bool:
    status = getattr(getattr(e, "resp", None), "status", None)
    text = str(getattr(e, "content", b"") or b"") + str(e)
    return str(status) == "429" or (str(status) == "403" and "ateLimitExceeded" in text)


def _execute(request, units: int = 10):
    """execute() with pacing; a rate-limit answer waits out the minute (up to RATE_LIMIT_WAITS times)."""
    for attempt in range(RATE_LIMIT_WAITS + 1):
        _pace(units)
        try:
            return request.execute(num_retries=2)
        except Exception as e:
            if not _rate_limited(e) or attempt == RATE_LIMIT_WAITS:
                raise
            log.info("Gmail rate limit; waiting a minute before carrying on")
            with _spent_lock:
                _spent.clear()
            time.sleep(65)


def _run(request, units: int = 10):
    """Executes an API request with pacing, retries for rate limits and Google-side errors; errors come out readable."""
    try:
        return _execute(request, units)
    except GmailError:
        raise
    except Exception as e:
        if getattr(getattr(e, "resp", None), "status", None) is not None or e.__class__.__name__ == "RefreshError":
            raise GmailError(explain(e)) from e
        raise


REDIRECT = "http://localhost:8765/"   # nothing needs to listen here: you copy the address the browser ends on
_pending: dict[str, dict[str, object]] = {}   # account schema -> {state: flow}


def save_client(text: str) -> None:
    """Stores the OAuth client JSON (Google Cloud -> Credentials -> OAuth client ID -> Desktop app)."""
    import json

    data = json.loads(text)
    if "installed" not in data and "web" not in data:
        raise ValueError("That isn't an OAuth client file (it should have an 'installed' section).")
    client_file().parent.mkdir(parents=True, exist_ok=True)
    client_file().write_text(json.dumps(data))
    client_file().chmod(0o600)


def start_auth() -> tuple[str, str]:
    """Returns (Google link, state). Open the link, allow access, then send back the address you end up on."""
    from google_auth_oauthlib.flow import Flow

    if not client_file().exists():
        raise FileNotFoundError("Add the OAuth client JSON first (Settings -> Gmail, or /data/gmail_credentials.json).")
    flow = Flow.from_client_secrets_file(str(client_file()), SCOPES, redirect_uri=REDIRECT)
    url, state = flow.authorization_url(access_type="offline", prompt="consent")
    from .users import schema

    mine = _pending.setdefault(schema(), {})
    mine[state] = flow
    while len(mine) > 5:
        mine.pop(next(iter(mine)))
    return url, state


def finish_auth(pasted: str) -> None:
    """Accepts the full address the browser ended on (http://localhost:8765/?state=...&code=...) or just the code."""
    import urllib.parse

    pasted = pasted.strip()
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(pasted).query)) if "code=" in pasted else {"code": pasted}
    from .users import schema

    mine = _pending.get(schema(), {})
    flow = mine.get(q.get("state", "")) or (next(iter(mine.values())) if mine else None)
    if flow is None:
        raise RuntimeError("Start again: the Google link is no longer pending (the service restarted).")
    flow.fetch_token(code=q["code"])
    token_file().parent.mkdir(parents=True, exist_ok=True)
    token_file().write_text(flow.credentials.to_json())
    token_file().chmod(0o600)
    mine.clear()


def authorize() -> int:
    """Command-line version of the same steps."""
    try:
        url, _ = start_auth()
    except FileNotFoundError as e:
        print(e)
        return 2
    print("1. Open this link and allow read-only access:\n\n" + url + "\n")
    print("2. Your browser then opens http://localhost:8765/... and shows an error page. That's expected.")
    pasted = input("3. Paste that whole address here: ")
    finish_auth(pasted)
    print(f"Saved {token_file()}.")
    return 0


def search_ids(svc, query: str, limit: int = 150) -> list[str]:
    ids: list[str] = []
    token = None
    while len(ids) < limit:
        resp = _run(svc.users().threads().list(userId="me", q=query, maxResults=min(100, limit - len(ids)),
                                               pageToken=token))
        ids += [t["id"] for t in resp.get("threads", [])]
        token = resp.get("nextPageToken")
        if not token:
            break
    return ids


def _body(payload: dict) -> str:
    plain, html = [], []

    def walk(p):
        mt = p.get("mimeType", "")
        data = p.get("body", {}).get("data")
        if data:
            text = base64.urlsafe_b64decode(data + "===").decode("utf-8", "replace")
            (plain if mt == "text/plain" else html if mt == "text/html" else plain).append(text)
        for part in p.get("parts", []) or []:
            walk(part)

    walk(payload)
    if plain:
        return "\n".join(plain)
    return html_to_text("\n".join(html), 100000)


def _msg(m: dict) -> dict:
    headers = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
    name, addr = email.utils.parseaddr(headers.get("from", ""))
    return {
        "id": m["id"],
        "thread_id": m["threadId"],
        "date": dt.datetime.fromtimestamp(int(m["internalDate"]) / 1000, dt.timezone.utc),
        "from_name": name,
        "from_addr": addr.lower(),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", ""),
        "labels": m.get("labelIds", []),
        "snippet": m.get("snippet", ""),
        "body": _body(m.get("payload", {})),
    }


def get_thread(svc, thread_id: str) -> dict:
    try:
        t = _execute(svc.users().threads().get(userId="me", id=thread_id, format="full"))
    except Exception as e:
        if getattr(getattr(e, "resp", None), "status", None) in (404, "404"):
            t = {}                      # deleted or moved since the search: skip it
        elif getattr(getattr(e, "resp", None), "status", None) is not None or e.__class__.__name__ == "RefreshError":
            raise GmailError(explain(e)) from e
        else:
            raise
    msgs = [_msg(m) for m in t.get("messages", [])]
    return {"id": thread_id, "messages": msgs, "url": f"https://mail.google.com/mail/u/0/#all/{thread_id}"}


def gmail_date(d: dt.datetime) -> str:
    return d.strftime("%Y/%m/%d")
