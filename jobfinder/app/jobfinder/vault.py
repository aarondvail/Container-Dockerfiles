"""Encrypts saved job-site passwords. The key comes from JOBFINDER_SECRET_KEY (any long random string; the
deploy script creates one). Lose or change the key and saved passwords can't be read: users save them again."""
from __future__ import annotations

import base64
import hashlib
import os


class VaultError(Exception):
    pass


def _fernet():
    from cryptography.fernet import Fernet

    secret = os.environ.get("JOBFINDER_SECRET_KEY", "")
    if len(secret) < 16:
        raise VaultError("Saving passwords needs JOBFINDER_SECRET_KEY (16+ characters) in JobFinder.env.")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"jobfinder-vault:" + secret.encode()).digest()))


def available() -> bool:
    try:
        _fernet()
        return True
    except VaultError:
        return False


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise VaultError("A saved password can't be read with the current JOBFINDER_SECRET_KEY; save it again.")
