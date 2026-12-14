"""Builds the Chrome extension zip (Profile -> Chrome extension) for this server, with its own API key.

Chrome only installs extensions from a web page through the Chrome Web Store, so it's loaded once with
chrome://extensions -> Developer mode -> Load unpacked. The files are in ./extension; config.js and manifest.json
are written for this server when you download it.
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import urllib.parse
import zipfile

HERE = pathlib.Path(__file__).parent / "extension"
VERSION = "1.0.0"


def public_base(request) -> str:
    """The address your browser uses for Job Finder (behind SWAG: the https name, not the container's)."""
    env = (os.environ.get("PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    h = request.headers
    proto = (h.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (h.get("x-forwarded-host") or h.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _match(base: str) -> str:
    """Chrome match patterns can't hold a port: http://host:9090 becomes http://host/*."""
    u = urllib.parse.urlsplit(base)
    return f"{u.scheme}://{u.hostname}/*"


def manifest(base: str) -> dict:
    server = _match(base)
    return {
        "manifest_version": 3, "name": "Job Finder", "version": VERSION,
        "description": "Auto apply in your own browser for Job Finder: reads Himalayas' employer link and fills in "
                       "applications. You press Submit.",
        "permissions": ["storage", "tabs"],
        "host_permissions": ["<all_urls>"],
        "background": {"service_worker": "background.js"},
        "action": {"default_popup": "popup.html", "default_title": "Job Finder",
                   "default_icon": {"16": "icon-16.png", "48": "icon-48.png", "128": "icon-128.png"}},
        "icons": {"16": "icon-16.png", "48": "icon-48.png", "128": "icon-128.png"},
        "content_scripts": [
            {"matches": [server], "js": ["jobfinder-page.js"], "run_at": "document_idle"},
            {"matches": ["https://himalayas.app/*"], "js": ["common.js", "himalayas.js"], "run_at": "document_idle"},
            {"matches": ["<all_urls>"], "exclude_matches": ["https://himalayas.app/*", server],
             "js": ["common.js", "apply.js"], "run_at": "document_idle", "all_frames": True},
        ],
    }


def build_zip(base: str, key: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("jobfinder-chrome/manifest.json", json.dumps(manifest(base), indent=2))
        z.writestr("jobfinder-chrome/config.js",
                   f"// Written for you by Job Finder. The key is yours: revoke it under Account if this folder leaks.\n"
                   f"const JF = {json.dumps({'server': base, 'key': key})};\n")
        for f in sorted(HERE.iterdir()):
            if f.is_file() and f.name not in ("manifest.json", "config.js"):
                z.write(f, f"jobfinder-chrome/{f.name}")
    return buf.getvalue()
