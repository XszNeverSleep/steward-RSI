"""Which health principal and phone cache belong to a logged-in account.

The gateway authenticates the browser (session cookie) or the phone (device token) and tells
the loopback backends who the caller is via ``X-Steward-Account`` / ``X-Steward-User``.
This module turns that identity into:

* the *owner* id the health store, memory and encrypted phone cache are bound to, and
* the directory the phone cache for that owner lives in.

One account may keep the machine's original single-user data (``PA_HEALTH_LEGACY_ACCOUNT``,
a username): it maps to ``HEALTH_USER_ID`` and the existing ``HEALTHSYNC_DATA_DIR`` so the
profile, memory and phone samples collected before accounts existed stay with their owner.
Every other account gets its own ``acct-<id>`` owner and ``$PA_PHONE_ACCOUNTS_DIR/<id>``
(default ``.local/phone-accounts/<id>`` in the repository).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import unquote

LEGACY_ENV = "PA_HEALTH_LEGACY_ACCOUNT"
ACCOUNTS_DIR_ENV = "PA_PHONE_ACCOUNTS_DIR"
ACCOUNT_HEADER = "X-Steward-Account"
USER_HEADER = "X-Steward-User"
DEVICE_HEADER = "X-Steward-Device"
_ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
_DEFAULT_OWNER = "local"
_DEFAULT_ACCOUNTS_DIR = Path(__file__).resolve().parents[3] / ".local" / "phone-accounts"


def legacy_owner() -> str:
    return os.environ.get("HEALTH_USER_ID") or _DEFAULT_OWNER


def owner_for(account_id: str, username: str) -> str | None:
    """Health principal for an account; None when the id is not a well-formed account id."""
    if not isinstance(account_id, str) or _ACCOUNT_ID.fullmatch(account_id) is None:
        return None
    legacy = os.environ.get(LEGACY_ENV, "").strip()
    if legacy and isinstance(username, str) and username.casefold() == legacy.casefold():
        return legacy_owner()
    return f"acct-{account_id}"


def phone_dir_for(owner: str) -> Path | None:
    """Encrypted phone cache directory for an owner, or None when it has none configured."""
    if owner == os.environ.get("HEALTHSYNC_OWNER_ID") and os.environ.get("HEALTHSYNC_DATA_DIR"):
        return Path(os.environ["HEALTHSYNC_DATA_DIR"]).expanduser()
    if not owner.startswith("acct-") or _ACCOUNT_ID.fullmatch(owner[5:]) is None:
        return None
    root = os.environ.get(ACCOUNTS_DIR_ENV, "").strip()
    return (Path(root).expanduser() if root else _DEFAULT_ACCOUNTS_DIR) / owner[5:]


def identity_from_headers(headers) -> tuple[str, str] | None:
    """(account_id, username) set by the gateway, or None for a direct loopback caller."""
    account_id = (headers.get(ACCOUNT_HEADER) or "").strip()
    if not account_id:
        return None
    username = unquote(headers.get(USER_HEADER) or "")
    if _ACCOUNT_ID.fullmatch(account_id) is None or not username or len(username) > 64:
        return None
    return account_id, username
