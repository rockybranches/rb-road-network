"""Workspaces in entry.py: each caller sees only its own rows, and a new
workspace starts with a copy of the sample data.

See harness.py for how the Worker is run without the Workers runtime.
"""

import asyncio
import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from harness import MIGRATIONS, ORIGIN, FakeD1, Harness, start

SAMPLE_KEY = "owner-chosen-sample-key-0123456789abcdef"


def _workspaces(h):
    return h.sql("SELECT id FROM workspaces WHERE id <> 'sample' ORDER BY created_at, id")


def _csv(*sites):
    point = start()
    lines = ["site,lat,lon"]
    for site in sites:
        lines.append(f"{site},{point['lat']},{point['lon']}")
    return "\n".join(lines) + "\n"


def _owner(h):
    """A caller holding the sample workspace's key."""
    h.env.SAMPLE_WORKSPACE_KEY = SAMPLE_KEY
    owner = h.browser()
    assert owner.call("POST", "/api/workspace/switch", {"key": SAMPLE_KEY}).status == 200
    return owner


def _sample_data(h):
    """Put one analysis with a detailed result and one batch in the sample
    workspace; returns (owner, analysis id, batch)."""
    owner = _owner(h)
    aid = owner.call("POST", "/api/analyses", {**start(), "label": "Sample site"}).json()["id"]
    owner.call("POST", f"/api/analyses/{aid}/detail")
    h.deliver()
    batch = owner.call(
        "POST", "/api/batches", {"csv": _csv("North", "South"), "radius_m": 2500, "label": "Sample batch"}
    ).json()
    owner.call("POST", f"/api/analyses/{batch['analyses'][0]['id']}/run")
    return owner, aid, batch


# -- getting a workspace -----------------------------------------------------


def test_asking_for_its_workspace_gives_the_browser_one(h):
    first = h.call("GET", "/api/workspace")
    assert first.status == 200
    assert first.json()["sample"] is False
    cookie = first.headers["set-cookie"].split("; ")
    assert cookie[0].startswith("rb_workspace=rbw_")
    assert {"Path=/", "HttpOnly", "SameSite=Lax", "Secure"} <= set(cookie)
    assert first.headers["cache-control"] == "no-store"
    assert len(_workspaces(h)) == 1
    assert h.call("GET", "/api/analyses").json() == {"analyses": []}

    # It is the same workspace from then on, and no other answer sets the cookie.
    created = h.call("POST", "/api/analyses", start())
    assert created.status == 201
    assert created.json()["sample_id"] is None
    assert "set-cookie" not in created.headers
    assert len(h.call("GET", "/api/analyses").json()["analyses"]) == 1
    assert h.call("GET", "/api/workspace").json()["id"] == first.json()["id"]
    assert len(_workspaces(h)) == 1


def test_the_key_is_stored_only_as_its_hash(h):
    h.call("GET", "/api/workspace")
    key = h.cookie.split("=", 1)[1]
    [(stored,)] = h.sql("SELECT key_hash FROM workspaces WHERE id <> 'sample'")
    assert stored == hashlib.sha256(key.encode()).hexdigest()
    assert key not in str(h.sql("SELECT * FROM workspaces"))


def test_routes_without_stored_rows_make_no_workspace(h):
    bare = h.browser(page=False)  # nothing here asks for a workspace first
    point = start()
    assert bare.call("GET", "/api/status").json()["workspace"] is None
    query = f"lat={point['lat']}&lon={point['lon']}&radius_m=2500"
    assert bare.call("GET", f"/api/analysis?{query}").status == 200
    assert bare.call("GET", f"/api/analysis.tex?{query}").status == 200
    # Nor does a path that is not a route, or a method no route takes.
    assert bare.call("GET", "/api/nothing-here").status == 404
    assert bare.call("GET", "/elsewhere").status == 404
    assert bare.call("PUT", "/api/analyses", {}).status == 404
    assert bare.cookie is None
    assert _workspaces(h) == []

    mine = bare.call("GET", "/api/workspace").json()
    assert mine["sample"] is False
    assert bare.call("GET", "/api/status").json()["workspace"] == mine


def test_only_asking_for_a_workspace_makes_one(h):
    """A request for stored rows from a caller with no workspace is turned
    away. It is not given a workspace, so it is not sent a cookie either: a
    download link or a script that runs outside the page's lock can never
    replace the browser's workspace."""
    bare = h.browser(page=False)
    for cookie in (None, "rb_workspace=rbw_" + "0" * 64, "rb_workspace=nonsense"):
        bare.cookie = cookie
        for method, path, body in [
            ("GET", "/api/analyses", None),
            ("POST", "/api/analyses", start()),
            ("GET", "/api/analyses/abc", None),
            ("GET", "/api/analyses/abc/area.geojson", None),
            ("GET", "/api/analyses/abc/report.tex", None),
            ("GET", "/api/analyses/abc/detail.geojson", None),
            ("DELETE", "/api/analyses/abc", None),
            ("GET", "/api/batches", None),
            ("POST", "/api/batches", {"csv": _csv("A")}),
            ("GET", "/api/batches/abc/summary.csv", None),
            ("GET", "/api/workspace/key", None),
        ]:
            resp = bare.call(method, path, body)
            assert resp.status == 401, (method, path, resp.body)
            assert "no workspace" in resp.json()["error"]
            assert "set-cookie" not in resp.headers
    assert _workspaces(h) == []
    assert h.sql("SELECT count(*) FROM analyses") == [(0,)]


def test_a_cookie_nobody_issued_gets_a_new_workspace(h):
    made_up = "rbw_" + "0" * 64
    resp = h.call("GET", "/api/workspace", headers={"cookie": f"rb_workspace={made_up}"})
    assert resp.status == 200
    # The browser is given a key of the Worker's choosing, not its own.
    assert h.cookie != f"rb_workspace={made_up}"
    assert len(_workspaces(h)) == 1


# -- isolation ---------------------------------------------------------------


def test_one_workspace_cannot_reach_anothers_rows(h):
    alice, bob = h, h.browser()
    aid = alice.call("POST", "/api/analyses", {**start(), "label": "Alice's"}).json()["id"]
    alice.call("POST", f"/api/analyses/{aid}/detail")
    h.deliver()
    batch = alice.call("POST", "/api/batches", {"csv": _csv("A", "B"), "radius_m": 2500}).json()
    bid, row = batch["id"], batch["analyses"][0]["id"]

    assert bob.call("GET", "/api/analyses").json() == {"analyses": []}
    assert bob.call("GET", "/api/batches").json() == {"batches": []}
    theirs = [
        ("GET", f"/api/analyses/{aid}"),
        ("GET", f"/api/analyses/{aid}/report.tex"),
        ("GET", f"/api/analyses/{aid}/area.geojson"),
        ("GET", f"/api/analyses/{aid}/detail"),
        ("GET", f"/api/analyses/{aid}/detail.geojson"),
        ("POST", f"/api/analyses/{aid}/detail"),
        ("POST", f"/api/analyses/{row}/run"),
        ("DELETE", f"/api/analyses/{aid}"),
        ("DELETE", f"/api/analyses/{row}"),
        ("GET", f"/api/batches/{bid}"),
        ("GET", f"/api/batches/{bid}/summary.csv"),
        ("POST", f"/api/batches/{bid}/detail"),
        ("DELETE", f"/api/batches/{bid}"),
    ]
    for method, path in theirs:
        resp = bob.call(method, path)
        assert resp.status == 404, (method, path, resp.body)
        assert resp.json() == {"error": "not found"}

    # Nothing of Alice's changed.
    assert alice.call("GET", f"/api/analyses/{aid}").json()["request"]["label"] == "Alice's"
    assert alice.call("GET", f"/api/analyses/{aid}/detail.geojson").status == 200
    rows = alice.call("GET", f"/api/batches/{bid}").json()["analyses"]
    assert [r["status"] for r in rows] == ["pending", "pending"]
    assert len(h.env.DETAILS.objects) == 1


def test_each_workspace_lists_only_its_own(h):
    alice, bob = h, h.browser()
    alice.call("POST", "/api/analyses", {**start(), "label": "A1"})
    bob.call("POST", "/api/analyses", {**start(), "label": "B1"})
    bob.call("POST", "/api/analyses", {**start(), "label": "B2"})
    bob.call("POST", "/api/batches", {"csv": _csv("X"), "label": "Bob's batch"})

    def labels(who):
        return sorted(a["request"]["label"] for a in who.call("GET", "/api/analyses").json()["analyses"])

    assert labels(alice) == ["A1"]
    assert labels(bob) == ["B1", "B2"]
    assert alice.call("GET", "/api/batches").json()["batches"] == []
    assert [b["label"] for b in bob.call("GET", "/api/batches").json()["batches"]] == ["Bob's batch"]


def test_a_row_without_a_workspace_is_shown_to_nobody(h):
    aid = h.call("POST", "/api/analyses", start()).json()["id"]
    h.sql("UPDATE analyses SET workspace_id = NULL")
    assert h.call("GET", "/api/analyses").json() == {"analyses": []}
    assert h.call("GET", f"/api/analyses/{aid}").status == 404
    assert h.browser().call("GET", f"/api/analyses/{aid}").status == 404


# -- the sample data ---------------------------------------------------------


def test_a_new_workspace_starts_with_a_copy_of_the_sample_data(h):
    owner, sample_aid, sample_batch = _sample_data(h)
    visitor = h.browser()

    [copy] = visitor.call("GET", "/api/analyses").json()["analyses"]
    assert copy["sample_id"] == sample_aid
    assert copy["id"] != sample_aid
    assert copy["request"]["label"] == "Sample site"
    original = owner.call("GET", f"/api/analyses/{sample_aid}").json()
    assert original["sample_id"] is None
    assert copy["summary"] == original["summary"]
    assert copy["created_at"] == original["created_at"]
    # The detailed file is not copied; it can be built again in the copy.
    assert original["detail"]["status"] == "done"
    assert copy["detail"] is None

    full = visitor.call("GET", f"/api/analyses/{copy['id']}").json()
    assert full["result"] == original["result"]
    assert visitor.call("GET", f"/api/analyses/{copy['id']}/report.tex").status == 200
    mine = visitor.call("GET", f"/api/analyses/{copy['id']}/area.geojson")
    assert mine.body == owner.call("GET", f"/api/analyses/{sample_aid}/area.geojson").body

    [batch] = visitor.call("GET", "/api/batches").json()["batches"]
    assert batch["sample_id"] == sample_batch["id"]
    assert batch["id"] != sample_batch["id"]
    assert (batch["label"], batch["sites"], batch["done"]) == ("Sample batch", 2, 1)
    rows = visitor.call("GET", f"/api/batches/{batch['id']}").json()["analyses"]
    assert [r["request"]["label"] for r in rows] == ["North", "South"]
    assert [r["status"] for r in rows] == ["done", "pending"]
    assert {r["batch_id"] for r in rows} == {batch["id"]}
    # The copied batch is the visitor's to carry on with.
    assert visitor.call("POST", f"/api/analyses/{rows[1]['id']}/run").json()["status"] == "done"
    assert owner.call("GET", f"/api/batches/{sample_batch['id']}").json()["done"] == 1


def test_a_sample_id_opens_the_callers_own_copy(h):
    owner, sample_aid, sample_batch = _sample_data(h)
    visitor = h.browser()
    [copy] = visitor.call("GET", "/api/analyses").json()["analyses"]

    by_sample_id = visitor.call("GET", f"/api/analyses/{sample_aid}").json()
    assert by_sample_id["id"] == copy["id"]
    assert visitor.call("GET", f"/api/analyses/{sample_aid}/area.geojson").status == 200
    assert visitor.call("GET", f"/api/batches/{sample_batch['id']}").json()["id"] != sample_batch["id"]

    # Even a delete through the sample's id removes only the copy.
    deleted = visitor.call("DELETE", f"/api/analyses/{sample_aid}").json()
    assert deleted == {"deleted": copy["id"]}
    assert visitor.call("GET", f"/api/analyses/{sample_aid}").status == 404
    assert owner.call("GET", f"/api/analyses/{sample_aid}").status == 200


def test_changing_a_copy_changes_nobody_elses(h):
    owner, sample_aid, sample_batch = _sample_data(h)
    one, two = h.browser(), h.browser()
    [copy_one] = one.call("GET", "/api/analyses").json()["analyses"]
    [copy_two] = two.call("GET", "/api/analyses").json()["analyses"]
    assert len({copy_one["id"], copy_two["id"], sample_aid}) == 3

    [batch_one] = one.call("GET", "/api/batches").json()["batches"]
    assert one.call("DELETE", f"/api/analyses/{copy_one['id']}").status == 200
    assert one.call("DELETE", f"/api/batches/{batch_one['id']}").status == 200
    assert one.call("GET", "/api/analyses").json() == {"analyses": []}
    assert one.call("GET", "/api/batches").json() == {"batches": []}

    assert len(two.call("GET", "/api/analyses").json()["analyses"]) == 1
    assert len(two.call("GET", "/api/batches").json()["batches"]) == 1
    assert owner.call("GET", f"/api/analyses/{sample_aid}").status == 200
    assert owner.call("GET", f"/api/batches/{sample_batch['id']}").json()["sites"] == 2
    # The sample's detailed file is still there, and still the owner's alone.
    assert owner.call("GET", f"/api/analyses/{sample_aid}/detail.geojson").status == 200
    assert two.call("GET", f"/api/analyses/{copy_two['id']}/detail.geojson").status == 409

    # A later visitor still gets the full sample.
    assert len(h.browser().call("GET", "/api/analyses").json()["analyses"]) == 1


def test_a_copy_gets_its_own_detailed_result(h):
    owner, sample_aid, _ = _sample_data(h)
    visitor = h.browser()
    [copy] = visitor.call("GET", "/api/analyses").json()["analyses"]
    assert visitor.call("POST", f"/api/analyses/{copy['id']}/detail").status == 202
    h.deliver()
    assert visitor.call("GET", f"/api/analyses/{copy['id']}/detail.geojson").status == 200
    assert sorted(h.env.DETAILS.objects) == sorted(
        [f"details/{sample_aid}.geojson", f"details/{copy['id']}.geojson"]
    )
    visitor.call("DELETE", f"/api/analyses/{copy['id']}")
    assert list(h.env.DETAILS.objects) == [f"details/{sample_aid}.geojson"]


def test_the_sample_workspace_opens_only_with_its_secret(h):
    owner, sample_aid, _ = _sample_data(h)
    assert owner.call("GET", "/api/workspace").json()["sample"] is True

    visitor = h.browser()
    for guess in ("sample", "s" * 40, SAMPLE_KEY + "x"):
        assert visitor.call("POST", "/api/workspace/switch", {"key": guess}).status == 400
        denied = h.browser().call("GET", "/api/analyses", headers={"authorization": f"Bearer {guess}"})
        assert denied.status == 401
    assert visitor.call("DELETE", f"/api/analyses/{sample_aid}").status == 200  # its copy
    assert owner.call("GET", f"/api/analyses/{sample_aid}").status == 200

    # With the secret unset, or too short to be a key, nothing opens it.
    for unusable in (None, "", "short"):
        h.env.SAMPLE_WORKSPACE_KEY = unusable
        assert owner.call("GET", "/api/workspace").json()["sample"] is False
        assert h.browser().call(
            "POST", "/api/workspace/switch", {"key": unusable or "sample"}
        ).status == 400


def test_what_the_owner_adds_to_the_sample_reaches_new_workspaces_only(h):
    owner = _owner(h)
    early = h.browser()
    assert early.call("GET", "/api/analyses").json() == {"analyses": []}
    owner.call("POST", "/api/analyses", {**start(), "label": "Added later"})
    assert early.call("GET", "/api/analyses").json() == {"analyses": []}
    [copy] = h.browser().call("GET", "/api/analyses").json()["analyses"]
    assert copy["request"]["label"] == "Added later"


def _while_copying(h, monkeypatch, before, change):
    """Run `change` on the sample data just before the statement of a new
    workspace's copy that starts with `before`."""
    real = h.worker.execute
    done = []

    async def execute(sql, *args):
        if sql.startswith(before) and not done:
            done.append(True)
            change()
        await real(sql, *args)

    monkeypatch.setattr(h.worker, "execute", execute)
    return done


def _no_part_copies(h, visitor):
    """The visitor has no empty batch and no row without its batch."""
    wid = visitor.call("GET", "/api/workspace").json()["id"]
    for batch in visitor.call("GET", "/api/batches").json()["batches"]:
        assert batch["sites"] > 0, batch
    assert h.sql(
        "SELECT count(*) FROM analyses WHERE workspace_id = ?1 AND batch_id IS NOT NULL "
        "AND batch_id NOT IN (SELECT id FROM batches WHERE workspace_id = ?1)",
        wid,
    ) == [(0,)]


def test_a_batch_being_made_in_the_sample_is_copied_whole_or_not_at_all(h):
    """Its owner has stored the batch but not yet its sites."""
    _, _, sample_batch = _sample_data(h)
    h.sql(
        "INSERT INTO batches (id, workspace_id, label, created_at) "
        "VALUES ('half-made', 'sample', 'Half made', '2026-12-10T00:00:00+00:00')"
    )
    visitor = h.browser()
    batches = visitor.call("GET", "/api/batches").json()["batches"]
    assert [b["label"] for b in batches] == ["Sample batch"]
    _no_part_copies(h, visitor)


def test_a_sample_batch_deleted_before_its_rows_are_copied_is_left_out(h, monkeypatch):
    _, _, sample_batch = _sample_data(h)

    def owner_deletes_the_rows():  # the first half of deleting a batch
        h.sql("DELETE FROM analyses WHERE batch_id = ?1", sample_batch["id"])

    done = _while_copying(h, monkeypatch, "INSERT INTO analyses (id, workspace_id, sample_id", owner_deletes_the_rows)
    visitor = h.browser()
    assert visitor.call("GET", "/api/batches").json() == {"batches": []}
    assert done
    assert len(visitor.call("GET", "/api/analyses").json()["analyses"]) == 1
    _no_part_copies(h, visitor)


def test_a_sample_batch_deleted_after_its_rows_are_copied_is_left_out(h, monkeypatch):
    _, _, sample_batch = _sample_data(h)

    def owner_deletes_the_batch():
        h.sql("DELETE FROM analyses WHERE batch_id = ?1", sample_batch["id"])
        h.sql("DELETE FROM batches WHERE id = ?1", sample_batch["id"])

    done = _while_copying(h, monkeypatch, "INSERT INTO batches (id, workspace_id, sample_id", owner_deletes_the_batch)
    visitor = h.browser()
    assert visitor.call("GET", "/api/batches").json() == {"batches": []}
    assert done
    assert len(visitor.call("GET", "/api/analyses").json()["analyses"]) == 1
    _no_part_copies(h, visitor)


def test_sample_copy_is_limited(h, entry, monkeypatch):
    owner = _owner(h)
    for n in range(3):
        owner.call("POST", "/api/analyses", {**start(), "label": f"S{n}"})
    owner.call("POST", "/api/batches", {"csv": _csv("A", "B", "C"), "label": "Too big"})
    monkeypatch.setattr(entry.ws, "SEED_MAX_ROWS", 4)
    visitor = h.browser()
    assert len(visitor.call("GET", "/api/analyses").json()["analyses"]) == 3
    assert visitor.call("GET", "/api/batches").json() == {"batches": []}


# -- keys for other clients --------------------------------------------------


def test_a_client_without_cookies_uses_a_bearer_key(h):
    made = h.browser().call("POST", "/api/workspace")
    assert made.status == 201
    assert "set-cookie" not in made.headers
    key = made.json()["key"]
    auth = {"authorization": f"Bearer {key}"}

    cli = h.browser()
    created = cli.call("POST", "/api/analyses", start(), headers=auth)
    assert created.status == 201
    assert "set-cookie" not in created.headers
    aid = created.json()["id"]
    assert cli.call("GET", f"/api/analyses/{aid}", headers=auth).status == 200
    assert cli.call("GET", "/api/workspace", headers=auth).json()["id"] == made.json()["id"]
    assert cli.cookie is None

    # Without the key it is somebody else's.
    assert h.browser().call("GET", f"/api/analyses/{aid}").status == 404


@pytest.mark.parametrize(
    "header", ["Bearer rbw_" + "f" * 64, "Bearer nonsense", "Bearer", "Basic dXNlcjpwdw=="]
)
def test_an_unknown_bearer_key_is_refused_not_replaced(h, header):
    resp = h.call("GET", "/api/analyses", headers={"authorization": header})
    assert resp.status == 401
    assert resp.json() == {"error": "unknown workspace key"}
    assert "set-cookie" not in resp.headers
    assert _workspaces(h) == []


def test_a_bearer_key_wins_over_the_cookie(h):
    h.call("POST", "/api/analyses", {**start(), "label": "browser's"})
    key = h.browser().call("POST", "/api/workspace").json()["key"]
    seen = h.call("GET", "/api/analyses", headers={"authorization": f"Bearer {key}"})
    assert seen.json() == {"analyses": []}


def test_a_browser_can_show_its_key_and_another_can_use_it(h):
    laptop, phone = h, h.browser()
    aid = laptop.call("POST", "/api/analyses", {**start(), "label": "On the laptop"}).json()["id"]
    shown = laptop.call("GET", "/api/workspace/key").json()
    assert f"rb_workspace={shown['key']}" == laptop.cookie

    phone.call("POST", "/api/analyses", {**start(), "label": "On the phone"})
    switched = phone.call("POST", "/api/workspace/switch", {"key": f"  {shown['key']}\n"})
    assert switched.status == 200
    assert switched.json()["id"] == shown["id"]
    assert phone.cookie == laptop.cookie
    assert phone.call("GET", f"/api/analyses/{aid}").json()["request"]["label"] == "On the laptop"

    for bad in ({"key": "rbw_" + "0" * 64}, {"key": 7}, {}):
        resp = h.browser().call("POST", "/api/workspace/switch", bad)
        assert resp.status == 400
        assert "set-cookie" not in resp.headers


# -- a page left behind by a switch --------------------------------------------


def test_a_page_showing_another_workspace_is_refused_before_it_stores_anything(h):
    """Two tabs share the cookie. One switches to the sample workspace; the
    other still shows the visitor's own, and must not save into the sample."""
    owner = _owner(h)  # only to set the secret
    tab = h.browser()
    tab.call("POST", "/api/analyses", {**start(), "label": "Mine"})
    mine = tab.call("GET", "/api/workspace").json()["id"]
    showing = {"x-rb-workspace": mine}
    assert tab.call("POST", "/api/analyses", {**start(), "label": "Also mine"}, headers=showing).status == 201

    # Another tab of the same browser switches; the cookie changes for both.
    assert tab.call("POST", "/api/workspace/switch", {"key": SAMPLE_KEY}).status == 200
    csv = _csv("A")
    for method, path, body in [
        ("POST", "/api/analyses", {**start(), "label": "Meant to be private"}),
        ("POST", "/api/batches", {"csv": csv, "label": "Meant to be private"}),
        ("GET", "/api/analyses", None),
        ("GET", "/api/batches", None),
        ("GET", "/api/workspace/key", None),
    ]:
        resp = tab.call(method, path, body, headers=showing)
        assert resp.status == 409, (method, path, resp.body)
        assert resp.json()["workspace_changed"] is True
        assert "key" not in resp.json()
    # Nothing reached the sample data, so nothing reaches new visitors.
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'") == [(0,)]
    assert h.sql("SELECT count(*) FROM batches WHERE workspace_id = 'sample'") == [(0,)]
    assert h.browser().call("GET", "/api/analyses").json() == {"analyses": []}
    assert owner.call("GET", "/api/analyses").json() == {"analyses": []}

    # Once the page has reloaded it names the workspace it is really in.
    now = tab.call("GET", "/api/workspace").json()
    assert now["sample"] is True
    ok = tab.call("POST", "/api/analyses", {**start(), "label": "A sample"}, headers={"x-rb-workspace": now["id"]})
    assert ok.status == 201


def test_requests_that_name_no_workspace_are_unaffected(h):
    # The command-line client and curl send no such header.
    made = h.browser().call("POST", "/api/workspace").json()
    auth = {"authorization": f"Bearer {made['key']}"}
    assert h.browser().call("POST", "/api/analyses", start(), headers=auth).status == 201
    right = {**auth, "x-rb-workspace": made["id"]}
    assert h.browser().call("GET", "/api/analyses", headers=right).status == 200
    wrong = {**auth, "x-rb-workspace": "someoneelse"}
    assert h.browser().call("GET", "/api/analyses", headers=wrong).status == 409


# -- requests from other sites -----------------------------------------------


def test_a_change_sent_from_another_site_is_refused(h):
    aid = h.call("POST", "/api/analyses", start()).json()["id"]
    elsewhere = {"origin": "https://evil.example"}
    for method, path, body in [
        ("POST", "/api/analyses", start()),
        ("DELETE", f"/api/analyses/{aid}", None),
        ("POST", "/api/workspace/switch", {"key": "x" * 40}),
        ("POST", "/api/workspace", None),
    ]:
        resp = h.call(method, path, body, headers=elsewhere)
        assert resp.status == 403, (method, path)
    assert len(h.call("GET", "/api/analyses").json()["analyses"]) == 1
    assert len(_workspaces(h)) == 1

    # The page itself sends its own origin.
    assert h.call("POST", "/api/analyses", start(), headers={"origin": ORIGIN}).status == 201


# -- housekeeping ------------------------------------------------------------


def _days_ago(days):
    then = datetime.now(timezone.utc) - timedelta(days=days)
    return then.isoformat(timespec="seconds")


def test_untouched_workspaces_are_removed_after_a_month(h):
    _sample_data(h)
    looked, used, recent = h.browser(), h.browser(), h.browser()
    looked.call("GET", "/api/analyses")
    recent.call("GET", "/api/analyses")
    used.call("POST", "/api/analyses", {**start(), "label": "Mine"})
    looked_id = looked.call("GET", "/api/workspace").json()["id"]
    used_id = used.call("GET", "/api/workspace").json()["id"]
    recent_id = recent.call("GET", "/api/workspace").json()["id"]
    h.sql(
        "UPDATE workspaces SET last_seen_at = ?1 WHERE id IN (?2, ?3, 'sample')",
        _days_ago(45),
        looked_id,
        used_id,
    )
    before = h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'")

    asyncio.run(h.worker.scheduled(None, None, None))

    left = {row[0] for row in h.sql("SELECT id FROM workspaces")}
    assert left == {"sample", used_id, recent_id}
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1", looked_id) == [(0,)]
    assert h.sql("SELECT count(*) FROM batches WHERE workspace_id = ?1", looked_id) == [(0,)]
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'") == before
    # The one that was used keeps everything, however old.
    assert len(used.call("GET", "/api/analyses").json()["analyses"]) == 2
    assert len(recent.call("GET", "/api/analyses").json()["analyses"]) == 1

    # The browser whose workspace went simply starts again from the sample,
    # the next time its page asks for its workspace.
    assert looked.call("GET", "/api/analyses").status == 401
    again = looked.call("GET", "/api/workspace")
    assert "set-cookie" in again.headers
    assert again.json()["id"] != looked_id
    labels = [a["request"]["label"] for a in looked.call("GET", "/api/analyses").json()["analyses"]]
    assert labels == ["Sample site"]


def test_a_cleanup_that_stops_halfway_is_finished_by_the_next(h, monkeypatch):
    """The workspace row is removed first. If the run stops before its
    copies are, they must not be left behind for good."""
    _sample_data(h)
    looked = h.browser()
    looked.call("GET", "/api/analyses")
    looked_id = looked.call("GET", "/api/workspace").json()["id"]
    used = h.browser()
    used.call("POST", "/api/analyses", {**start(), "label": "Mine"})
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id = ?2", _days_ago(45), looked_id)
    h.sql("UPDATE analyses SET workspace_id = NULL WHERE label = 'Mine'")  # stored before workspaces
    kept = h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'")

    real = h.worker.execute

    async def stops(sql, *args):
        if sql.startswith("DELETE FROM analyses"):
            raise RuntimeError("the Worker stopped")
        await real(sql, *args)

    with monkeypatch.context() as patched:
        patched.setattr(h.worker, "execute", stops)
        with pytest.raises(RuntimeError):
            asyncio.run(h.worker.purge())
    assert h.sql("SELECT count(*) FROM workspaces WHERE id = ?1", looked_id) == [(0,)]
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1", looked_id) != [(0,)]
    assert h.sql("SELECT count(*) FROM batches WHERE workspace_id = ?1", looked_id) != [(0,)]

    asyncio.run(h.worker.purge())
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1", looked_id) == [(0,)]
    assert h.sql("SELECT count(*) FROM batches WHERE workspace_id = ?1", looked_id) == [(0,)]
    # Nothing else went with them: not the sample data, and not a row from
    # before workspaces that was never given one.
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'") == kept
    assert h.sql("SELECT count(*) FROM analyses WHERE label = 'Mine'") == [(1,)]
    assert h.sql(
        "SELECT count(*) FROM analyses WHERE workspace_id IS NOT NULL "
        "AND workspace_id NOT IN (SELECT id FROM workspaces)"
    ) == [(0,)]


def test_the_cleanup_can_remove_all_the_copies_a_run_can_leave(entry):
    """Otherwise copies of removed workspaces would pile up at the busiest."""
    most_left_by_one_run = entry.PURGE_LIMIT * entry.ws.SEED_MAX_ROWS
    assert entry.ORPHAN_CHUNK * entry.ORPHAN_PASSES >= 2 * most_left_by_one_run
    # Within what a Worker on the free plan may ask of the database in one run.
    assert 2 + 2 * (1 + entry.ORPHAN_PASSES) < 50


def test_copies_are_removed_a_chunk_at_a_time_until_none_are_left(h, entry, monkeypatch):
    _sample_data(h)
    monkeypatch.setattr(entry, "ORPHAN_CHUNK", 3)
    for n in range(10):
        h.sql(
            "INSERT INTO analyses (id, workspace_id, lat, lon, radius_m, tons_per_person, "
            "min_km2, status, created_at) VALUES (?1, 'w-gone', 33, -84, 1000, 1, 1, "
            "'pending', '2026-01-01T00:00:00+00:00')",
            f"gone-{n}",
        )
    kept = h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'")
    left = "SELECT count(*) FROM analyses WHERE workspace_id = 'w-gone'"
    assert h.sql(left) == [(10,)]

    monkeypatch.setattr(entry, "ORPHAN_PASSES", 2)  # a run that cannot finish
    asyncio.run(h.worker.purge())
    assert h.sql(left) == [(4,)]
    monkeypatch.setattr(entry, "ORPHAN_PASSES", 4)  # and one that can
    asyncio.run(h.worker.purge())
    assert h.sql(left) == [(0,)]
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'") == kept


def test_a_workspace_in_use_is_noted(h):
    h.call("GET", "/api/analyses")
    [(seen, changed)] = h.sql("SELECT last_seen_at, changed_at FROM workspaces WHERE id <> 'sample'")
    assert changed is None
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id <> 'sample'", _days_ago(2))
    h.call("GET", "/api/analyses")
    [(seen_now,)] = h.sql("SELECT last_seen_at FROM workspaces WHERE id <> 'sample'")
    assert seen_now >= seen

    # Looking changes nothing; running something marks the workspace as used.
    assert h.sql("SELECT changed_at FROM workspaces WHERE id <> 'sample'") == [(None,)]
    h.call("POST", "/api/analyses", start())
    [(changed,)] = h.sql("SELECT changed_at FROM workspaces WHERE id <> 'sample'")
    assert changed is not None
    h.call("POST", "/api/analyses", start())
    assert h.sql("SELECT changed_at FROM workspaces WHERE id <> 'sample'") == [(changed,)]


def test_the_cookie_is_set_only_where_the_page_asks_one_request_at_a_time(h):
    """Any answer that sets the cookie can arrive late and put back a
    workspace the browser has since left. So for a page, only asking for
    its workspace and switching set it, and the page does those under one
    lock; nothing else does, however long ago the cookie was issued."""
    h.call("GET", "/api/workspace")
    key = h.cookie
    mine = {"x-rb-workspace": h.call("GET", "/api/workspace").json()["id"]}
    aid = h.call("POST", "/api/analyses", start(), headers=mine).json()["id"]
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id <> 'sample'", _days_ago(20))
    for method, path, body in [
        ("GET", "/api/status", None),
        ("GET", "/api/analyses", None),
        ("GET", f"/api/analyses/{aid}", None),
        ("POST", "/api/analyses", start()),
        ("GET", "/api/batches", None),
        ("GET", "/api/workspace/key", None),
        ("DELETE", f"/api/analyses/{aid}", None),
    ]:
        resp = h.call(method, path, body, headers=mine)
        assert resp.status in (200, 201), (method, path, resp.body)
        assert "set-cookie" not in resp.headers, (method, path)

    # Asking for the workspace renews the cookie: same key, fresh lifetime.
    renewed = h.call("GET", "/api/workspace", headers=mine)
    assert renewed.headers["set-cookie"].split(";")[0] == key
    assert "Max-Age=34560000" in renewed.headers["set-cookie"]
    # A bearer key has no cookie to renew.
    made = h.browser().call("POST", "/api/workspace").json()
    resp = h.browser().call("GET", "/api/workspace", headers={"authorization": f"Bearer {made['key']}"})
    assert "set-cookie" not in resp.headers


def test_a_page_whose_cookie_no_longer_opens_anything_is_sent_back_to_start(h):
    """It is not quietly given a new workspace on whatever request it was
    making; it reloads and asks for one in the ordinary way."""
    h.call("GET", "/api/workspace")
    mine = {"x-rb-workspace": h.call("GET", "/api/workspace").json()["id"]}
    h.sql("DELETE FROM workspaces WHERE id <> 'sample'")
    for cookie in (h.cookie, None):
        tab = h.browser(page=False)
        tab.cookie = cookie
        resp = tab.call("POST", "/api/analyses", start(), headers=mine)
        assert resp.status == 409 and resp.json()["workspace_changed"] is True
        assert "set-cookie" not in resp.headers
    assert _workspaces(h) == []
    assert h.sql("SELECT count(*) FROM analyses") == [(0,)]


def test_a_request_that_changes_nothing_does_not_count_as_use(h):
    """Only a workspace that really ran, deleted or built something is kept
    from the cleanup; a request that was refused is not use."""
    _, sample_aid, sample_batch = _sample_data(h)
    other = h.browser()
    theirs = other.call("POST", "/api/analyses", start()).json()["id"]
    visitor = h.browser()
    [copy] = visitor.call("GET", "/api/analyses").json()["analyses"]
    [batch] = visitor.call("GET", "/api/batches").json()["batches"]
    rows = visitor.call("GET", f"/api/batches/{batch['id']}").json()["analyses"]
    done_row = next(r for r in rows if r["status"] == "done")

    def untouched():
        return h.sql(
            "SELECT changed_at FROM workspaces WHERE id = ?1",
            visitor.call("GET", "/api/workspace").json()["id"],
        ) == [(None,)]

    refused = [
        ("POST", "/api/analyses", {"lat": 95, "lon": 0}, 400),  # out of range
        ("POST", "/api/analyses", {**start(), "lat": 10, "lon": 10}, 400),  # no road data
        ("POST", "/api/batches", {"csv": "not,a,sites,file\n"}, 400),
        ("POST", "/api/batches", {}, 400),
        ("DELETE", "/api/analyses/doesnotexist", None, 404),
        ("DELETE", f"/api/analyses/{theirs}", None, 404),
        ("DELETE", "/api/batches/doesnotexist", None, 404),
        ("POST", "/api/analyses/doesnotexist/run", None, 404),
        ("POST", "/api/analyses/doesnotexist/detail", None, 404),
        ("POST", f"/api/analyses/{theirs}/detail", None, 404),
        ("POST", "/api/nothing-here", None, 404),
        # Running a row that is already done changes nothing either.
        ("POST", f"/api/analyses/{done_row['id']}/run", None, 200),
    ]
    for method, path, body, status in refused:
        resp = visitor.call(method, path, body)
        assert resp.status == status, (method, path, resp.body)
        assert untouched(), (method, path)


@pytest.mark.parametrize("change", ["run", "batch", "run row", "detail", "delete", "delete batch"])
def test_each_real_change_counts_as_use(h, change):
    _sample_data(h)
    visitor = h.browser()
    [copy] = visitor.call("GET", "/api/analyses").json()["analyses"]
    [batch] = visitor.call("GET", "/api/batches").json()["batches"]
    rows = visitor.call("GET", f"/api/batches/{batch['id']}").json()["analyses"]
    pending = next(r for r in rows if r["status"] == "pending")
    wid = visitor.call("GET", "/api/workspace").json()["id"]
    assert h.sql("SELECT changed_at FROM workspaces WHERE id = ?1", wid) == [(None,)]
    method, path, body = {
        "run": ("POST", "/api/analyses", start()),
        "batch": ("POST", "/api/batches", {"csv": _csv("A")}),
        "run row": ("POST", f"/api/analyses/{pending['id']}/run", None),
        "detail": ("POST", f"/api/analyses/{copy['id']}/detail", None),
        "delete": ("DELETE", f"/api/analyses/{copy['id']}", None),
        "delete batch": ("DELETE", f"/api/batches/{batch['id']}", None),
    }[change]
    assert visitor.call(method, path, body).status in (200, 201, 202)
    [(changed,)] = h.sql("SELECT changed_at FROM workspaces WHERE id = ?1", wid)
    assert changed is not None


def _purge_just_before_the_touch(h, monkeypatch):
    """Make the cleanup run in the gap between a request finding its
    workspace and noting that it was seen."""
    real = h.worker.execute
    state = {"purged": False}

    async def execute(sql, *args):
        if sql.startswith("UPDATE workspaces SET last_seen_at") and not state["purged"]:
            state["purged"] = True
            await h.worker.purge()
        await real(sql, *args)

    monkeypatch.setattr(h.worker, "execute", execute)
    return state


def test_a_browser_whose_workspace_is_removed_mid_request_starts_afresh(h, monkeypatch):
    _sample_data(h)
    h.call("GET", "/api/analyses")
    old_cookie = h.cookie
    old_id = h.call("GET", "/api/workspace").json()["id"]
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id = ?2", _days_ago(45), old_id)
    state = _purge_just_before_the_touch(h, monkeypatch)

    # The page names the workspace it is showing, as it does on every request.
    lost = h.call(
        "POST", "/api/analyses", {**start(), "label": "After a long break"},
        headers={"x-rb-workspace": old_id},
    )  # fmt: skip
    assert state["purged"]
    assert h.sql("SELECT count(*) FROM workspaces WHERE id = ?1", old_id) == [(0,)]
    # Nothing was stored under the workspace that had just been removed, or
    # anywhere else: the page is told to start afresh.
    assert lost.status == 409 and lost.json()["workspace_changed"] is True
    assert "set-cookie" not in lost.headers
    assert h.sql("SELECT count(*) FROM analyses WHERE label = 'After a long break'") == [(0,)]
    assert h.sql("SELECT count(*) FROM analyses WHERE workspace_id = ?1", old_id) == [(0,)]

    # Reloaded, it asks for its workspace, is given a new one, and carries on.
    new_id = h.call("GET", "/api/workspace").json()["id"]
    assert new_id != old_id and h.cookie != old_cookie
    again = h.call(
        "POST", "/api/analyses", {**start(), "label": "After a long break"},
        headers={"x-rb-workspace": new_id},
    )  # fmt: skip
    assert again.status == 201
    labels = [a["request"]["label"] for a in h.call("GET", "/api/analyses").json()["analyses"]]
    assert sorted(labels) == ["After a long break", "Sample site"]


def test_a_bearer_key_whose_workspace_is_removed_mid_request_is_refused(h, monkeypatch):
    made = h.browser().call("POST", "/api/workspace").json()
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id = ?2", _days_ago(45), made["id"])
    state = _purge_just_before_the_touch(h, monkeypatch)
    before = h.sql("SELECT count(*) FROM analyses")

    resp = h.browser().call(
        "POST", "/api/analyses", start(), headers={"authorization": f"Bearer {made['key']}"}
    )
    assert state["purged"]
    assert resp.status == 401
    assert "set-cookie" not in resp.headers
    assert h.sql("SELECT count(*) FROM analyses") == before
    assert _workspaces(h) == []


def test_a_workspace_touched_first_survives_the_cleanup(h):
    """The other order: seen again before the cleanup looks, it is kept."""
    _sample_data(h)
    h.call("GET", "/api/analyses")
    wid = h.call("GET", "/api/workspace").json()["id"]
    h.sql("UPDATE workspaces SET last_seen_at = ?1 WHERE id = ?2", _days_ago(45), wid)
    assert h.call("GET", "/api/analyses").status == 200  # touches it
    asyncio.run(h.worker.purge())
    assert h.call("GET", "/api/workspace").json()["id"] == wid
    assert len(h.call("GET", "/api/analyses").json()["analyses"]) == 1


# -- the migration -----------------------------------------------------------


def test_rows_from_before_workspaces_become_the_sample_data(entry):
    """Apply the migrations up to 0004, store rows the old way, then 0005."""
    db = sqlite3.connect(":memory:")
    scripts = sorted(MIGRATIONS.glob("*.sql"))
    assert scripts[4].name == "0005_workspaces.sql"
    for path in scripts[:4]:
        db.executescript(path.read_text())
    db.execute("INSERT INTO batches VALUES ('b-old', 'Old batch', '2026-11-12T10:00:00+00:00')")
    db.executemany(
        "INSERT INTO analyses (id, batch_id, seq, label, lat, lon, radius_m, tons_per_person, "
        "min_km2, status, created_at) VALUES (?, ?, ?, ?, 33.7, -84.4, 75000, 4.5, 0, 'pending', ?)",
        [
            ("a-old", None, 0, "Shared before", "2026-11-11T09:00:00+00:00"),
            ("r-old", "b-old", 0, "Old site", "2026-11-12T10:00:00+00:00"),
        ],
    )
    for path in scripts[4:]:
        db.executescript(path.read_text())
    assert db.execute("SELECT DISTINCT workspace_id FROM analyses").fetchall() == [("sample",)]
    assert db.execute("SELECT workspace_id FROM batches").fetchall() == [("sample",)]

    # A Worker on that database gives each visitor a copy of the old rows...
    h = Harness(entry)
    fake = FakeD1.__new__(FakeD1)
    fake.db = db
    h.env.DB = fake
    visitor, other = h.browser(), h.browser()
    [copy] = visitor.call("GET", "/api/analyses").json()["analyses"]
    assert (copy["request"]["label"], copy["sample_id"]) == ("Shared before", "a-old")
    [batch] = visitor.call("GET", "/api/batches").json()["batches"]
    assert (batch["label"], batch["sites"]) == ("Old batch", 1)
    # ...old links still open, on the copy...
    assert visitor.call("GET", "/api/analyses/a-old").json()["id"] == copy["id"]
    # ...and nobody can delete the originals for everyone else any more.
    assert visitor.call("DELETE", "/api/analyses/a-old").status == 200
    assert visitor.call("DELETE", "/api/batches/b-old").status == 200
    assert len(other.call("GET", "/api/analyses").json()["analyses"]) == 1
    assert len(other.call("GET", "/api/batches").json()["batches"]) == 1
    assert db.execute("SELECT count(*) FROM analyses WHERE workspace_id = 'sample'").fetchone() == (2,)
