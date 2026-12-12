"""Tenants in entry.py: a signed-in Rocky Branches platform customer has one
workspace on every device, and the platform decides whether they may use it.

See harness.py: FakePlatform stands in for rb-platform's ServiceAccess
entrypoint, and a Client's `session` is its rb_session cookie.
"""

import asyncio
from datetime import datetime, timedelta, timezone

from harness import start
from test_entry_workspaces import SAMPLE_KEY, _csv, _owner, _sample_data


def _signed_in(h, name="alice", page=True):
    browser = h.browser(page)
    browser.session = name
    return browser


def _tenant_ids(h):
    return dict(h.sql("SELECT tenant_id, id FROM workspaces WHERE tenant_id IS NOT NULL"))


def _labels(client, path="/api/analyses"):
    return sorted(a["request"]["label"] for a in client.call("GET", path).json()["analyses"])


# -- one workspace per tenant -----------------------------------------------------


def test_a_signed_in_customer_has_one_workspace_on_every_device(h):
    _sample_data(h)
    laptop, phone = _signed_in(h), _signed_in(h)

    mine = laptop.call("GET", "/api/workspace")
    assert mine.status == 200
    body = mine.json()
    assert body["account"] == {"email": "alice@example.com"}
    assert body["tenant"] is True and body["sample"] is False
    assert "set-cookie" not in mine.headers  # the session is the key
    assert _labels(laptop) == ["Sample site"]  # starts with the sample data

    created = laptop.call("POST", "/api/analyses", {**start(), "label": "Mine"})
    assert created.status == 201
    assert phone.call("GET", "/api/workspace").json()["id"] == body["id"]
    assert _labels(phone) == ["Mine", "Sample site"]
    assert phone.call("GET", f"/api/analyses/{created.json()['id']}").status == 200

    # Another customer, and a visitor who isn't signed in, see none of it.
    bob = _signed_in(h, "bob")
    assert bob.call("GET", "/api/workspace").json()["id"] != body["id"]
    assert _labels(bob) == ["Sample site"]
    assert bob.call("GET", f"/api/analyses/{created.json()['id']}").status == 404
    guest = h.browser()
    assert guest.call("GET", "/api/workspace").json()["account"] is None
    assert guest.call("GET", f"/api/analyses/{created.json()['id']}").status == 404
    assert set(_tenant_ids(h)) == {"u-alice", "u-bob"}


def test_a_tenant_workspace_is_made_by_any_route_and_only_once(h):
    _sample_data(h)
    bare = _signed_in(h, page=False)  # never asks for its workspace first
    assert bare.call("GET", "/api/analyses").status == 200
    assert bare.call("POST", "/api/analyses", {**start(), "label": "Mine"}).status == 201
    assert bare.call("GET", "/api/batches").status == 200
    assert len(_tenant_ids(h)) == 1
    sample_copies = h.sql(
        "SELECT count(*) FROM analyses WHERE workspace_id = ?1 AND sample_id IS NOT NULL",
        _tenant_ids(h)["u-alice"],
    )
    assert sample_copies == [(3,)]  # the sample analysis and the two batch rows, once


def test_two_requests_arriving_together_make_one_workspace(h, entry):
    _sample_data(h)
    session = {"cookie": "rb_session=alice"}

    async def both():
        def request():
            from types import SimpleNamespace

            async def text():
                return ""

            return SimpleNamespace(
                url="https://roads.test/api/analyses", method="GET", text=text, headers=session
            )

        return await asyncio.gather(h.worker.fetch(request()), h.worker.fetch(request()))

    answers = asyncio.run(both())
    assert [a.status for a in answers] == [200, 200]
    assert len(_tenant_ids(h)) == 1
    copies = h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1", _tenant_ids(h)["u-alice"])
    assert copies == [(3,)]


# -- the platform's access policy ---------------------------------------------------


def test_the_platform_decides_who_may_use_the_service(h):
    alice = _signed_in(h)
    assert alice.call("POST", "/api/analyses", {**start(), "label": "Mine"}).status == 201

    h.env.PLATFORM.access["u-alice"] = "revoked"
    for method, path in (
        ("GET", "/api/workspace"),
        ("GET", "/api/analyses"),
        ("POST", "/api/analyses"),
        ("GET", "/api/batches"),
    ):
        refused = alice.call(method, path, start() if method == "POST" else None)
        assert refused.status == 403, path
        assert "removed" in refused.json()["error"]
    # Running without saving needs no workspace, so it still works; the
    # status shows who is signed in and that they lack access.
    assert alice.call("GET", "/api/analysis?lat=32.5&lon=-84.9&radius_m=2500").status in (200, 400)
    status = alice.call("GET", "/api/status").json()
    assert status["account"] == {"email": "alice@example.com", "access": "revoked"}
    assert status["workspace"] is None

    # Their work is kept, and comes back with their access.
    h.env.PLATFORM.access.pop("u-alice")
    assert _labels(alice) == ["Mine"]


def test_a_customer_without_the_service_is_told_where_to_ask(h):
    h.env.PLATFORM.access["u-alice"] = "requested"
    refused = _signed_in(h).call("GET", "/api/workspace")
    assert refused.status == 403
    assert "waiting" in refused.json()["error"]
    assert "app.rockybranches.com" in refused.json()["error"]


def test_when_the_platform_cannot_be_asked_nothing_is_guessed(h):
    alice = _signed_in(h)
    alice.call("POST", "/api/analyses", {**start(), "label": "Mine"})
    h.env.PLATFORM.down = True

    for path in ("/api/workspace", "/api/analyses"):
        down = alice.call("GET", path)
        assert down.status == 503, path
        assert "set-cookie" not in down.headers  # not quietly given a guest workspace
    status = alice.call("GET", "/api/status")
    assert status.status == 200
    assert "sign-in" in status.json()["account_problem"]
    # Visitors who aren't signed in never ask the platform, so they are unaffected.
    assert h.browser().call("GET", "/api/workspace").status == 200


def test_two_session_cookies_count_as_signed_out(h):
    confused = h.browser()
    confused.session = "rb_session=evil; rb_session=alice"
    answer = confused.call("GET", "/api/workspace").json()
    assert answer["account"] is None and answer["tenant"] is False
    assert not [c for c in h.env.PLATFORM.calls if c[0] == "forSession"]
    for bad in ("rb_session=", "rb_session=has spaces", "rb_session=" + "x" * 101):
        odd = h.browser()
        odd.session = bad
        assert odd.call("GET", "/api/workspace").json()["account"] is None


def test_without_a_platform_binding_everyone_is_a_guest(h):
    del h.env.PLATFORM
    alice = _signed_in(h)
    answer = alice.call("GET", "/api/workspace")
    assert answer.status == 200
    assert answer.json()["account"] is None
    assert answer.headers["set-cookie"].startswith("rb_workspace=")


# -- a guest's work moves in -------------------------------------------------------


def test_a_guests_own_work_moves_into_the_account_on_sign_in(h):
    _sample_data(h)
    browser = h.browser()
    guest_id = browser.call("GET", "/api/workspace").json()["id"]
    mine = browser.call("POST", "/api/analyses", {**start(), "label": "Before sign-in"}).json()
    batch = browser.call(
        "POST", "/api/batches", {"csv": _csv("A"), "radius_m": 2500, "label": "Guest batch"}
    ).json()
    browser.call("POST", f"/api/analyses/{mine['id']}/detail")
    h.deliver()

    browser.session = "alice"
    arrived = browser.call("GET", "/api/workspace")
    assert arrived.json()["account"] == {"email": "alice@example.com"}
    # The guest cookie is removed, and the guest workspace with it.
    assert arrived.headers["set-cookie"].startswith("rb_workspace=;")
    assert "Max-Age=0" in arrived.headers["set-cookie"]
    assert browser.cookie is None
    assert h.sql("SELECT count(*) FROM workspaces WHERE id = ?1", guest_id) == [(0,)]

    # Its own work is there under the same ids, its sample copies are not doubled.
    assert _labels(browser) == ["Before sign-in", "Sample site"]
    assert sorted(b["label"] for b in browser.call("GET", "/api/batches").json()["batches"]) == [
        "Guest batch",
        "Sample batch",
    ]
    assert browser.call("GET", f"/api/batches/{batch['id']}").status == 200
    moved = browser.call("GET", f"/api/analyses/{mine['id']}").json()
    assert moved["detail"]["status"] == "done"
    assert browser.call("GET", f"/api/analyses/{mine['id']}/detail.geojson").status == 200

    # The copies left behind go with the next cleanup.
    asyncio.run(h.worker.scheduled(None, None, None))
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1", guest_id) == [(0,)]
    # And the tenant's workspace counts as used.
    assert h.sql(
        "SELECT changed_at IS NOT NULL FROM workspaces WHERE tenant_id = 'u-alice'"
    ) == [(1,)]


def test_work_moves_only_when_the_page_asks_for_its_workspace(h):
    browser = h.browser()
    browser.call("POST", "/api/analyses", {**start(), "label": "Guest"})
    guest_id = browser.call("GET", "/api/workspace").json()["id"]
    browser.session = "alice"
    browser.page = False
    # Other routes already use the tenant's workspace, and leave the guest alone.
    assert _labels(browser) == []
    assert h.sql("SELECT count(*) FROM workspaces WHERE id = ?1", guest_id) == [(1,)]
    assert browser.call("GET", "/api/workspace").status == 200
    assert _labels(browser) == ["Guest"]


def test_a_page_left_showing_the_guest_workspace_starts_afresh(h):
    browser = h.browser()
    guest_id = browser.call("GET", "/api/workspace").json()["id"]
    browser.session = "alice"  # signed in from another tab
    stale = browser.call(
        "POST", "/api/analyses", start(), headers={"x-rb-workspace": guest_id}
    )
    assert stale.status == 409 and stale.json()["workspace_changed"] is True
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1 AND sample_id IS NULL", guest_id) == [(0,)]


def test_switching_to_a_guest_key_while_signed_in_moves_its_work_in(h):
    other = h.browser()
    other.call("POST", "/api/analyses", {**start(), "label": "From the other browser"})
    key = other.call("GET", "/api/workspace/key").json()["key"]

    alice = _signed_in(h)
    tenant_id = alice.call("GET", "/api/workspace").json()["id"]
    switched = alice.call("POST", "/api/workspace/switch", {"key": key})
    assert switched.status == 200
    assert switched.json()["id"] == tenant_id and switched.json()["moved"] is True
    assert "set-cookie" not in switched.headers
    assert _labels(alice) == ["From the other browser"]
    # The other browser's workspace is gone; it starts afresh.
    assert other.call("GET", "/api/analyses").status == 401


def test_another_accounts_key_does_not_switch_a_signed_in_browser(h):
    bob = _signed_in(h, "bob")
    bob.call("POST", "/api/analyses", {**start(), "label": "Bob's"})
    bob_key = bob.call("POST", "/api/workspace/key").json()["key"]
    alice = _signed_in(h)
    assert alice.call("POST", "/api/workspace/switch", {"key": bob_key}).status == 409
    assert _labels(alice) == []
    assert _labels(bob) == ["Bob's"]


def test_the_owner_still_edits_the_sample_when_signed_in(h):
    owner = _owner(h)
    owner.session = "alice"
    assert owner.call("GET", "/api/workspace").json()["sample"] is True
    assert owner.call("POST", "/api/analyses", {**start(), "label": "New sample"}).status == 201
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'") == [(1,)]
    # Switching to the sample's key while signed in works as before.
    alice = _signed_in(h)
    assert alice.call("POST", "/api/workspace/switch", {"key": SAMPLE_KEY}).json()["sample"] is True


# -- command-line keys for tenants ---------------------------------------------------


def test_a_tenant_makes_a_command_line_key_and_a_new_one_replaces_it(h):
    alice = _signed_in(h)
    alice.call("POST", "/api/analyses", {**start(), "label": "Mine"})
    assert alice.call("GET", "/api/workspace/key").status == 409  # no browser key to show

    first = alice.call("POST", "/api/workspace/key")
    assert first.status == 201
    key = first.json()["key"]
    cli = h.browser(page=False)
    bearer = {"authorization": f"Bearer {key}"}
    listed = cli.call("GET", "/api/analyses", headers=bearer)
    assert listed.status == 200
    assert [a["request"]["label"] for a in listed.json()["analyses"]] == ["Mine"]
    assert cli.call("GET", "/api/workspace/key", headers=bearer).json()["key"] == key

    second = alice.call("POST", "/api/workspace/key").json()["key"]
    assert cli.call("GET", "/api/analyses", headers=bearer).status == 401
    assert cli.call("GET", "/api/analyses", headers={"authorization": f"Bearer {second}"}).status == 200


def test_a_tenants_key_stops_working_with_their_access(h):
    alice = _signed_in(h)
    key = alice.call("POST", "/api/workspace/key").json()["key"]
    bearer = {"authorization": f"Bearer {key}"}
    cli = h.browser(page=False)
    assert cli.call("GET", "/api/analyses", headers=bearer).status == 200

    h.env.PLATFORM.access["u-alice"] = "revoked"
    assert cli.call("GET", "/api/analyses", headers=bearer).status == 403
    h.env.PLATFORM.down = True
    assert cli.call("GET", "/api/analyses", headers=bearer).status == 503

    # A browser that switched to the key is held to the same rule.
    h.env.PLATFORM.down = False
    h.env.PLATFORM.access.pop("u-alice")
    holder = h.browser()
    assert holder.call("POST", "/api/workspace/switch", {"key": key}).status == 200
    assert holder.call("GET", "/api/analyses").status == 200
    h.env.PLATFORM.access["u-alice"] = "revoked"
    assert holder.call("GET", "/api/analyses").status == 403
    assert holder.call("POST", "/api/workspace/switch", {"key": key}).status == 403


def test_a_guest_has_no_command_line_key_to_make(h):
    guest = h.browser()
    guest.call("GET", "/api/workspace")
    assert guest.call("POST", "/api/workspace/key").status == 409


# -- cleanup ---------------------------------------------------------------------


def test_the_cleanup_never_removes_a_tenants_workspace(h):
    alice = _signed_in(h)
    wid = alice.call("GET", "/api/workspace").json()["id"]
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds")
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id = ?2", old, wid)
    asyncio.run(h.worker.scheduled(None, None, None))
    assert h.sql("SELECT count(*) FROM workspaces WHERE id = ?1", wid) == [(1,)]
    assert alice.call("GET", "/api/workspace").json()["id"] == wid


# -- sign in to save (the default) --------------------------------------------------


def _sign_in_to_save(h):
    h.env.GUEST_WORKSPACES = None  # unset, as in wrangler.jsonc's default
    return h


def test_a_visitor_who_is_not_signed_in_sees_the_sample_read_only(h):
    _, sample_aid, batch = _sample_data(h)
    _sign_in_to_save(h)
    visitor = h.browser()

    mine = visitor.call("GET", "/api/workspace")
    assert mine.status == 200
    assert mine.json()["read_only"] is True
    assert mine.json()["sample"] is False  # not told they are editing it
    assert mine.json()["account"] is None
    assert "set-cookie" not in mine.headers  # no guest workspace is made
    assert h.sql("SELECT count(*) FROM workspaces WHERE id NOT IN ('sample')") == [(0,)]

    assert _labels(visitor) == ["Sample site"]
    assert visitor.call("GET", f"/api/analyses/{sample_aid}").status == 200
    assert visitor.call("GET", f"/api/analyses/{sample_aid}/area.geojson").status == 200
    assert visitor.call("GET", f"/api/batches/{batch['id']}").status == 200

    for method, path, body in (
        ("POST", "/api/analyses", start()),
        ("POST", "/api/batches", {"csv": "site,lat,lon\n", "label": "x"}),
        ("DELETE", f"/api/analyses/{sample_aid}", None),
        ("POST", f"/api/analyses/{sample_aid}/detail", None),
        ("POST", f"/api/analyses/{batch['analyses'][1]['id']}/run", None),
        ("DELETE", f"/api/batches/{batch['id']}", None),
        ("GET", "/api/workspace/key", None),
    ):
        refused = visitor.call(method, path, body)
        assert refused.status == 401, path
        assert "Sign in" in refused.json()["error"]
    # The sample itself is untouched.
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'") == [(3,)]


def test_a_visitor_can_still_run_an_analysis_without_saving_it(h):
    _sign_in_to_save(h)
    visitor = h.browser()
    ran = visitor.call("POST", "/api/analysis", start())
    assert ran.status == 200
    body = ran.json()
    assert body["request"]["label"] == "Columbus ext"
    assert body["area"]["type"] == "FeatureCollection"
    assert body["report"]["counties"]
    assert h.sql("SELECT count(*) FROM analyses") == [(0,)]
    # Like every change, it must come from this site's page.
    assert visitor.call("POST", "/api/analysis", start(), headers={"origin": "https://evil.test"}).status == 403


def test_new_guest_workspaces_are_not_made_and_old_ones_open_read_only(h):
    # A browser that got a guest workspace before the switch to sign in to save.
    browser = h.browser()
    browser.call("POST", "/api/analyses", {**start(), "label": "Old guest work"})
    key = browser.call("GET", "/api/workspace/key").json()["key"]
    _sign_in_to_save(h)

    assert h.browser(page=False).call("POST", "/api/workspace").status == 403
    assert browser.call("GET", "/api/workspace").json()["read_only"] is True
    assert _labels(browser) == ["Old guest work"]
    assert browser.call("POST", "/api/analyses", start()).status == 401
    cli = h.browser(page=False)
    bearer = {"authorization": f"Bearer {key}"}
    assert cli.call("GET", "/api/analyses", headers=bearer).status == 200
    assert cli.call("POST", "/api/analyses", start(), headers=bearer).status == 401

    # Signing in moves it into the account, where it can be changed.
    browser.session = "alice"
    assert browser.call("GET", "/api/workspace").json()["read_only"] is False
    assert _labels(browser) == ["Old guest work"]
    assert browser.call("POST", "/api/analyses", {**start(), "label": "New"}).status == 201


def test_signed_in_customers_and_the_sample_owner_still_save(h):
    _sign_in_to_save(h)
    alice = _signed_in(h)
    assert alice.call("POST", "/api/analyses", {**start(), "label": "Mine"}).status == 201
    owner = _owner(h)
    assert owner.call("GET", "/api/workspace").json()["sample"] is True
    assert owner.call("POST", "/api/analyses", {**start(), "label": "Sample"}).status == 201


def test_a_visitor_whose_page_shows_the_sample_starts_afresh_after_signing_in(h):
    _sign_in_to_save(h)
    visitor = h.browser()
    assert visitor.call("GET", "/api/workspace").json()["id"] == "sample"
    visitor.session = "alice"  # signed in from another tab
    stale = visitor.call("GET", "/api/analyses", headers={"x-rb-workspace": "sample"})
    assert stale.status == 409 and stale.json()["workspace_changed"] is True


def test_the_status_shows_a_visitor_the_read_only_sample(h):
    _sign_in_to_save(h)
    status = h.browser().call("GET", "/api/status").json()
    assert status["workspace"]["read_only"] is True
    assert status["account"] is None
    assert status["login_url"] == "https://login.rockybranches.com"
