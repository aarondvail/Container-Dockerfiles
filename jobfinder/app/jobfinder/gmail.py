"""Read-only Gmail access (scope gmail.readonly). Nothing here can send, label, archive or delete."""
from __future__ import annotations

import base64
import datetime as dt
import email.utils
import os
import pathlib

from .rules import html_to_text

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


def service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(token_file()), SCOPES)
    if not creds.valid and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_file().write_text(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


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
        resp = svc.users().threads().list(userId="me", q=query, maxResults=min(100, limit - len(ids)),
                                          pageToken=token).execute()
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
    t = svc.users().threads().get(userId="me", id=thread_id, format="full").execute()
    msgs = [_msg(m) for m in t.get("messages", [])]
    return {"id": thread_id, "messages": msgs, "url": f"https://mail.google.com/mail/u/0/#all/{thread_id}"}


def gmail_date(d: dt.datetime) -> str:
    return d.strftime("%Y/%m/%d")
