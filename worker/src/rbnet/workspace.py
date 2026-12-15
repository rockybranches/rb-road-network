"""Workspaces: who a request belongs to, and what a new one starts with.

The Worker has no accounts. A workspace is identified by a random key that
the Worker makes up when a client asks for a workspace:

- the map page keeps it in a cookie that page scripts cannot read;
- the command-line client sends it as `Authorization: Bearer <key>`.

Whoever holds the key has the workspace, so it is treated like a password:
the database stores only its SHA-256 (see `key_hash`), and it is long enough
that it cannot be guessed.

Nothing here imports Cloudflare modules; entry.py does the storage.
"""

import hashlib
import hmac
import re
import secrets
from urllib.parse import urlparse

# The workspace whose rows every new workspace starts with a copy of.
SAMPLE_ID = "sample"

COOKIE_NAME = "rb_workspace"
# Browsers cap a cookie's life at about 400 days; it is renewed on use.
COOKIE_MAX_AGE_S = 400 * 24 * 3600
KEY_PREFIX = "rbw_"
# What may arrive as a key: ours, or a SAMPLE_WORKSPACE_KEY the owner chose.
_KEY = re.compile(r"[A-Za-z0-9_-]{32,128}")

# A new workspace copies at most this many sample rows. Stand-alone analyses
# come first, newest first; then whole batches, newest first, while they fit.
SEED_MAX_ROWS = 200


def new_key():
    return KEY_PREFIX + secrets.token_hex(32)


def valid_key(key):
    return isinstance(key, str) and _KEY.fullmatch(key) is not None


def key_hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def same_key(a, b):
    """Compare two keys without leaking where they differ."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def bearer_key(header):
    """The key in an Authorization header, or None if there is no such header.

    A header that is present but not `Bearer <key>` gives "", which no
    workspace has, so a client that meant to send a key is told it failed
    instead of silently being given a new, empty workspace.
    """
    if not header:
        return None
    scheme, _, value = str(header).strip().partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return value.strip()


def cookie_key(header):
    """The workspace key in a Cookie header, or None."""
    if not header:
        return None
    for part in str(header).split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME:
            value = value.strip()
            return value if valid_key(value) else None
    return None


def set_cookie(key, secure):
    """The Set-Cookie value that gives a browser its workspace key.

    HttpOnly keeps it from page scripts; SameSite=Lax keeps another site
    from acting in the workspace by sending the browser here.
    """
    parts = [
        f"{COOKIE_NAME}={key}",
        "Path=/",
        f"Max-Age={COOKIE_MAX_AGE_S}",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie(secure):
    """The Set-Cookie value that removes the workspace cookie."""
    parts = [f"{COOKIE_NAME}=", "Path=/", "Max-Age=0", "HttpOnly", "SameSite=Lax"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def is_https(url):
    return urlparse(url).scheme == "https"


def same_origin(url, origin):
    """Whether a request that changes something came from this site's page.

    Browsers send Origin with such requests. No header (the command-line
    client, curl) is fine: without a browser there is no cookie to misuse.
    """
    if not origin:
        return True
    here, there = urlparse(url), urlparse(str(origin))
    return (here.scheme, here.netloc) == (there.scheme, there.netloc)


def plan_seed(analyses, new_id, max_rows=None):
    """Choose the sample rows a new workspace gets, and name their copies.

    `analyses` are the sample workspace's rows, read in one statement, as
    {'id', 'batch_id', 'batch_created_at'}, newest first; 'batch_created_at'
    is the creation time of the row's batch, or None if it has no batch or
    its batch is not there. Returns (batch_copies, analysis_copies): lists
    of {'old', 'new'} and {'old', 'new', 'batch'}, where 'batch' is the
    copy's batch id or None.

    A batch is copied whole or not at all, so no copy is a batch with sites
    missing. The batches are taken from the rows themselves, not read
    separately: a batch being made or deleted at this moment is either here
    with all its rows or not here.
    """
    if max_rows is None:
        max_rows = SEED_MAX_ROWS
    alone = [a for a in analyses if a["batch_id"] is None][:max_rows]
    copies = [{"old": a["id"], "new": new_id(), "batch": None} for a in alone]
    by_batch = {}
    made = {}
    for a in analyses:
        if a["batch_id"] is not None and a["batch_created_at"] is not None:
            by_batch.setdefault(a["batch_id"], []).append(a)
            made[a["batch_id"]] = a["batch_created_at"]
    newest_first = sorted(sorted(made), key=lambda bid: made[bid], reverse=True)
    batch_copies = []
    for bid in newest_first:
        rows = by_batch[bid]
        if len(copies) + len(rows) > max_rows:
            continue
        copy = {"old": bid, "new": new_id()}
        batch_copies.append(copy)
        copies.extend(
            {"old": a["id"], "new": new_id(), "batch": copy["new"]} for a in rows
        )
    return batch_copies, copies
