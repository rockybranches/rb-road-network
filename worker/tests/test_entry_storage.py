"""Batch inputs from the customer's Rocky Branches platform storage.

See harness.py: FakePlatform stands in for rb-platform's ServiceAccess
entrypoint, including its datasets / readDataset / saveDataset calls, and a
Client's `session` is its rb_session cookie.
"""

import json

from test_entry_workspaces import _csv


def _signed_in(h, name="alice"):
    browser = h.browser()
    browser.session = name
    return browser


def _subjects(h, method):
    return [json.loads(c[1]) for c in h.env.PLATFORM.calls if c[0] == method]


def test_a_signed_in_customer_sees_only_their_own_csvs(h):
    mine = h.env.PLATFORM.add_file("u-alice", "Georgia sites", "georgia.csv", _csv("A"))
    h.env.PLATFORM.add_file("u-bob", "Bob's sites", "bob.csv", _csv("B"))

    listed = _signed_in(h).call("GET", "/api/platform/datasets")
    assert listed.status == 200
    body = listed.json()
    assert [s["datasetId"] for s in body["sources"]] == [mine["datasetId"]]
    assert body["sources"][0]["filename"] == "georgia.csv"
    assert body["datasets_url"] == "https://app.rockybranches.com/data"
    # The platform was shown the visitor's own session.
    assert _subjects(h, "datasets") == [{"session": "alice"}]


def test_a_batch_starts_from_a_stored_csv(h):
    stored = h.env.PLATFORM.add_file("u-alice", "Georgia sites", "georgia.csv", _csv("North", "South"))
    alice = _signed_in(h)

    made = alice.call("POST", "/api/batches", {"dataset_id": stored["datasetId"], "radius_m": 2500})
    assert made.status == 201
    batch = made.json()
    assert batch["label"] == "Georgia sites"  # named after the dataset unless given a name
    assert [a["request"]["label"] for a in batch["analyses"]] == ["North", "South"]
    assert batch["source"]["datasetId"] == stored["datasetId"]
    assert all(a["status"] == "pending" for a in batch["analyses"])

    named = alice.call(
        "POST",
        "/api/batches",
        {"dataset_id": stored["datasetId"], "file_id": stored["fileId"], "label": "Run 2", "radius_m": 2500},
    )
    assert named.status == 201 and named.json()["label"] == "Run 2"

    # It is already stored: asking to save it again makes no copy.
    again = alice.call(
        "POST", "/api/batches", {"dataset_id": stored["datasetId"], "save_to_platform": True, "radius_m": 2500}
    )
    assert again.status == 201 and "saved" not in again.json()
    assert len(h.env.PLATFORM.files) == 1


def test_another_customers_csv_cannot_be_used(h):
    bobs = h.env.PLATFORM.add_file("u-bob", "Bob's sites", "bob.csv", _csv("B"))
    alice = _signed_in(h)
    refused = alice.call("POST", "/api/batches", {"dataset_id": bobs["datasetId"], "radius_m": 2500})
    assert refused.status == 404
    assert alice.call("GET", "/api/batches").json()["batches"] == []


def test_a_stored_csv_is_checked_like_an_uploaded_one(h):
    bad = h.env.PLATFORM.add_file("u-alice", "Not sites", "x.csv", "name,value\na,1\n")
    alice = _signed_in(h)
    refused = alice.call("POST", "/api/batches", {"dataset_id": bad["datasetId"]})
    assert refused.status == 400
    assert "header row" in refused.json()["error"]
    both = alice.call("POST", "/api/batches", {"dataset_id": bad["datasetId"], "csv": _csv("A")})
    assert both.status == 400


def test_a_new_csv_is_saved_to_storage_and_run(h):
    alice = _signed_in(h)
    text = _csv("East", "West")
    made = alice.call(
        "POST",
        "/api/batches",
        {"csv": text, "label": "New sites", "save_to_platform": True, "radius_m": 2500},
    )
    assert made.status == 201
    batch = made.json()
    assert batch["saved"]["name"] == "New sites"
    assert batch["saved"]["filename"] == "New sites.csv"
    assert len(batch["analyses"]) == 2
    stored = [f for f in h.env.PLATFORM.files if f["owner"] == "u-alice"]
    assert [f["text"] for f in stored] == [text]

    # The saved CSV is then one to start from.
    listed = alice.call("GET", "/api/platform/datasets").json()["sources"]
    assert [s["name"] for s in listed] == ["New sites"]


def test_a_csv_that_is_not_usable_is_not_saved(h):
    alice = _signed_in(h)
    refused = alice.call("POST", "/api/batches", {"csv": "a,b\n1,2\n", "save_to_platform": True})
    assert refused.status == 400
    assert h.env.PLATFORM.files == []
    alone = alice.call("POST", "/api/platform/datasets", {"csv": "a,b\n1,2\n", "name": "Bad"})
    assert alone.status == 400
    assert h.env.PLATFORM.files == []


def test_no_batch_is_made_when_saving_fails(h):
    h.env.PLATFORM.full = True
    alice = _signed_in(h)
    refused = alice.call("POST", "/api/batches", {"csv": _csv("A"), "save_to_platform": True, "radius_m": 2500})
    assert refused.status == 413
    assert "full" in refused.json()["error"]
    assert alice.call("GET", "/api/batches").json()["batches"] == []


def test_a_csv_can_be_saved_without_running_it(h):
    alice = _signed_in(h)
    saved = alice.call("POST", "/api/platform/datasets", {"csv": _csv("A"), "name": "Later"})
    assert saved.status == 201
    assert saved.json()["saved"]["filename"] == "Later.csv"
    assert alice.call("GET", "/api/batches").json()["batches"] == []


def test_a_visitor_who_is_not_signed_in_is_asked_to_sign_in(h):
    h.env.GUEST_WORKSPACES = None
    guest = h.browser()
    for method, path, body in [
        ("GET", "/api/platform/datasets", None),
        ("POST", "/api/platform/datasets", {"csv": _csv("A")}),
        ("POST", "/api/batches", {"dataset_id": "d1"}),
    ]:
        answer = guest.call(method, path, body)
        assert answer.status == 401, (method, path)
        assert "Sign in" in answer.json()["error"]
    assert not [c for c in h.env.PLATFORM.calls if c[0] in ("datasets", "readDataset", "saveDataset")]


def test_a_guest_workspace_has_no_platform_storage(h):
    # Guest workspaces allowed (the harness default), but no account.
    guest = h.browser()
    answer = guest.call("GET", "/api/platform/datasets")
    assert answer.status == 401
    assert "Sign in" in answer.json()["error"]


def test_a_command_line_key_uses_its_owners_storage(h):
    stored = h.env.PLATFORM.add_file("u-alice", "Georgia sites", "georgia.csv", _csv("A"))
    alice = _signed_in(h)
    key = alice.call("POST", "/api/workspace/key").json()["key"]
    cli = h.browser(page=False)
    bearer = {"authorization": f"Bearer {key}"}

    listed = cli.call("GET", "/api/platform/datasets", headers=bearer)
    assert listed.status == 200
    assert [s["datasetId"] for s in listed.json()["sources"]] == [stored["datasetId"]]
    made = cli.call("POST", "/api/batches", {"dataset_id": stored["datasetId"], "radius_m": 2500}, headers=bearer)
    assert made.status == 201
    assert _subjects(h, "readDataset") == [{"user": "u-alice"}]

    # Someone else signed in in the same browser still uses the key's owner's storage.
    cli.session = "bob"
    cli.call("GET", "/api/platform/datasets", headers=bearer)
    assert _subjects(h, "datasets")[-1] == {"user": "u-alice"}


def test_the_platform_decides_access(h):
    stored = h.env.PLATFORM.add_file("u-alice", "Georgia sites", "georgia.csv", _csv("A"))
    alice = _signed_in(h)
    assert alice.call("GET", "/api/platform/datasets").status == 200
    h.env.PLATFORM.access["u-alice"] = "revoked"
    assert alice.call("GET", "/api/platform/datasets").status == 403
    assert alice.call("POST", "/api/batches", {"dataset_id": stored["datasetId"]}).status == 403


def test_storage_that_cannot_be_reached_is_not_guessed_at(h):
    alice = _signed_in(h)
    assert alice.call("GET", "/api/workspace").status == 200

    async def broken(*args):
        return "not json"

    h.env.PLATFORM.datasets = broken
    answer = alice.call("GET", "/api/platform/datasets")
    assert answer.status == 503
    assert "storage" in answer.json()["error"]


def test_the_page_names_its_workspace_for_storage_too(h):
    alice = _signed_in(h)
    shown = alice.call("GET", "/api/workspace").json()["id"]
    assert alice.call("GET", "/api/platform/datasets", headers={"x-rb-workspace": shown}).status == 200
    moved = alice.call("GET", "/api/platform/datasets", headers={"x-rb-workspace": "elsewhere"})
    assert moved.status == 409


def test_a_saved_csv_keeps_its_name_as_typed():
    from rbnet.storage import filename_for

    assert filename_for("Claude test sites (delete me)") == "Claude test sites (delete me).csv"
    assert filename_for("Georgia/Alabama: sites") == "GeorgiaAlabama sites.csv"
    assert filename_for("already.csv") == "already.csv"
    assert filename_for("  ") == "sites.csv"
