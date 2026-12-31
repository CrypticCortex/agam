"""Browser access key.

Codex is denied restricted knowledge on disk, so an open port would be a way
around that rule. The key lives in ``knowledge/sealed``, which the Codex guard
and permission profile already deny. ``agam ui`` turns it into a short-lived
ticket, and the page trades the ticket for a token kept by that browser.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import secrets
import time

from agam import paths

TICKET_SECONDS = 120


def key_path() -> Path:
    # The service always serves ~/.agam, whatever AGAM_DATA_HOME says in a shell.
    return paths._home() / ".agam" / "knowledge" / "sealed" / "ui.key"


def load_key(*, create: bool = False) -> bytes | None:
    path = key_path()
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(secrets.token_hex(32))
    try:
        key = path.read_text(encoding="ascii").strip().encode()
    except (OSError, UnicodeError):
        return None
    return key if len(key) == 64 else None


def _sign(key: bytes, message: str) -> str:
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def session_token(key: bytes) -> str:
    return _sign(key, "session")


def make_ticket(key: bytes, now: float | None = None) -> str:
    stamp = f"{int(time.time() if now is None else now)}.{secrets.token_hex(8)}"
    return f"{stamp}.{_sign(key, 'ticket:' + stamp)}"


def check_ticket(key: bytes, ticket: str, now: float | None = None) -> bool:
    stamp, _, signature = ticket.rpartition(".")
    seconds, _, nonce = stamp.partition(".")
    if not (seconds.isascii() and seconds.isdigit() and len(seconds) < 12 and len(nonce) == 16):
        return False
    age = (time.time() if now is None else now) - int(seconds)
    expected = _sign(key, "ticket:" + stamp)
    return -5 <= age <= TICKET_SECONDS and hmac.compare_digest(
        signature.encode(), expected.encode()
    )


def check_token(key: bytes, token: str) -> bool:
    return hmac.compare_digest(token.encode(), session_token(key).encode())
