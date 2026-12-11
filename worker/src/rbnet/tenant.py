"""Tenants: Rocky Branches platform customers, and the platform's say on access.

A tenant is a customer of the Rocky Branches platform (app.rockybranches.com),
identified by their rockybranches-auth user id: the id every platform table is
keyed by. Each tenant has one workspace here, whatever browser or device they
use (see entry.py, "Workspaces").

Who a visitor is, and whether they may use this service, is the platform's to
decide. The Worker asks it over the PLATFORM service binding, which points at
the platform's `ServiceAccess` entrypoint (RPC; see rb-platform's README,
"Access policy for services' own Workers"):

  forSession(token, service) -> {"user": {"id", "email"} | null, "access": ...}
  forUser(user_id, service)  -> {"access": ...}

Only access "active" lets a tenant in. Anything that cannot be read as one of
those answers is treated as no answer at all, and the caller refuses.

Nothing here imports Cloudflare modules; entry.py makes the calls.
"""

import json
import re

# rockybranches-auth's cookie, set for all of rockybranches.com.
SESSION_COOKIE = "rb_session"
# What rockybranches-auth issues; it ignores anything else (see rb-platform's
# lib/auth.ts, `wellFormed`).
_TOKEN = re.compile(r"[\w-]{1,100}", re.ASCII)
# The name this service has on the platform (rb-platform's services.ts).
SERVICE_ID = "rb-road-network"
ACCESS = ("active", "requested", "available", "revoked")

PLATFORM_URL = "https://app.rockybranches.com"
LOGIN_URL = "https://login.rockybranches.com"


class BadAnswer(ValueError):
    """The platform's answer was not one this module knows how to read."""


def session_token(cookie_header):
    """The rb_session token in a Cookie header, or None.

    Exactly one is expected. Another page under rockybranches.com can add a
    second one, and choosing between them would let that page decide who the
    visitor is; rockybranches-auth's README says to treat that visitor as
    signed out, and so this does.
    """
    values = []
    for part in str(cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE:
            values.append(value.strip())
    if len(values) != 1 or not _TOKEN.fullmatch(values[0]):
        return None
    return values[0]


def _load(text):
    try:
        data = json.loads(str(text))
    except (TypeError, ValueError):
        raise BadAnswer("not JSON") from None
    if not isinstance(data, dict):
        raise BadAnswer("not a JSON object")
    return data


def _access(value):
    if value not in ACCESS:
        raise BadAnswer(f"unknown access {value!r}")
    return value


def read_session_answer(text):
    """forSession's answer as {'id', 'email', 'access'}, or None if signed out."""
    data = _load(text)
    user = data.get("user")
    if user is None:
        return None
    if not isinstance(user, dict):
        raise BadAnswer("user is not an object")
    uid, email = user.get("id"), user.get("email")
    if not isinstance(uid, str) or not uid or len(uid) > 100 or not isinstance(email, str):
        raise BadAnswer("user has no id or email")
    return {"id": uid, "email": email, "access": _access(data.get("access"))}


def read_user_answer(text):
    """forUser's answer: the access string."""
    return _access(_load(text).get("access"))


def refusal(access):
    """What a signed-in customer without access is told."""
    if access == "revoked":
        why = "Your access to rb-road-network was removed on the Rocky Branches platform."
    elif access == "requested":
        why = "Your request for rb-road-network is waiting on the Rocky Branches platform."
    else:
        why = "Your Rocky Branches account does not have rb-road-network yet."
    return f"{why} See {PLATFORM_URL}/services, or get in touch if you think that's a mistake."
