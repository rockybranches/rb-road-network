"""The detailed-result routes and queue consumer in entry.py.

See harness.py for how the Worker is run without the Workers runtime.
"""

import asyncio
import json
from types import SimpleNamespace

from harness import FakeMessage
from harness import start as _start


# -- tests -------------------------------------------------------------------


def test_detail_is_built_in_the_background(h):
    created = h.call("POST", "/api/analyses", _start())
    assert created.status == 201, created.body
    aid = created.json()["id"]
    assert created.json()["detail"] is None

    # Not asked for yet.
    assert h.call("GET", f"/api/analyses/{aid}/detail.geojson").status == 409

    queued = h.call("POST", f"/api/analyses/{aid}/detail")
    assert queued.status == 202
    assert queued.json()["queued"] == 1
    assert queued.json()["analyses"][0]["detail"]["status"] == "queued"
    assert h.env.DETAIL_QUEUE.sent == [{"id": aid}]

    # Asking again while it waits does not queue it twice.
    assert h.call("POST", f"/api/analyses/{aid}/detail").json()["queued"] == 0
    assert len(h.env.DETAIL_QUEUE.sent) == 1

    pending = h.call("GET", f"/api/analyses/{aid}/detail.geojson")
    assert pending.status == 409
    assert "not ready" in pending.json()["error"]

    [message] = h.deliver()
    assert message.outcome == "ack"

    detail = h.call("GET", f"/api/analyses/{aid}/detail").json()["detail"]
    assert detail["status"] == "done"
    assert detail["points"] == 21
    assert detail["completed_at"]

    resp = h.call("GET", f"/api/analyses/{aid}/detail.geojson")
    assert resp.status == 200
    assert resp.headers["content-type"] == "application/geo+json"
    assert "Columbus_ext-detail.geojson" in resp.headers["content-disposition"]
    doc = json.loads(resp.body)
    assert [f["properties"]["name"] for f in doc["features"]] == [
        "StartPoint",
        "AccessibleArea",
    ]
    assert len(doc["features"][1]["geometry"]["coordinates"]) == 21
    assert detail["bytes"] == len(resp.body)

    # The full record carries the detail state too.
    assert h.call("GET", f"/api/analyses/{aid}").json()["detail"]["status"] == "done"

    # Done: asking again changes nothing.
    assert h.call("POST", f"/api/analyses/{aid}/detail").json()["queued"] == 0

    # Deleting the analysis deletes the file.
    assert h.call("DELETE", f"/api/analyses/{aid}").status == 200
    assert h.env.DETAILS.objects == {}


def test_detail_uses_the_datasets_of_the_stored_result(h):
    aid = h.call("POST", "/api/analyses", _start()).json()["id"]
    h.env.ROADS_DATASET = "osm-newer"  # not loaded; the detail must not use it
    h.call("POST", f"/api/analyses/{aid}/detail")
    h.deliver()
    detail = h.call("GET", f"/api/analyses/{aid}/detail").json()["detail"]
    assert detail["status"] == "done"


def test_analysis_error_fails_the_detail_without_retry(h):
    aid = h.call("POST", "/api/analyses", _start()).json()["id"]
    h.env.DB.db.execute("DELETE FROM raster_tiles WHERE layer = 'roads'")
    h.call("POST", f"/api/analyses/{aid}/detail")
    [message] = h.deliver()
    assert message.outcome == "ack"
    detail = h.call("GET", f"/api/analyses/{aid}/detail").json()["detail"]
    assert detail["status"] == "failed"
    assert "no road data" in detail["error"]
    resp = h.call("GET", f"/api/analyses/{aid}/detail.geojson")
    assert resp.status == 409
    assert "failed" in resp.json()["error"]

    # A failed detail can be asked for again.
    assert h.call("POST", f"/api/analyses/{aid}/detail").json()["queued"] == 1


def test_unexpected_error_is_retried_then_recorded(h, monkeypatch):
    aid = h.call("POST", "/api/analyses", _start()).json()["id"]
    h.call("POST", f"/api/analyses/{aid}/detail")

    async def broken(*args, **kwargs):
        raise RuntimeError("R2 is down")

    monkeypatch.setattr(h.env.DETAILS, "put", broken)
    job = list(h.env.DETAIL_QUEUE.sent)
    [first] = h.deliver(attempts=1)
    assert first.outcome == "retry"
    assert h.call("GET", f"/api/analyses/{aid}/detail").json()["detail"]["status"] == "running"

    h.env.DETAIL_QUEUE.sent.extend(job)
    [last] = h.deliver(attempts=3)
    assert last.outcome == "ack"
    detail = h.call("GET", f"/api/analyses/{aid}/detail").json()["detail"]
    assert detail["status"] == "failed"
    assert "internal error" in detail["error"]


def test_stale_job_is_queued_again(h):
    aid = h.call("POST", "/api/analyses", _start()).json()["id"]
    h.call("POST", f"/api/analyses/{aid}/detail")
    h.env.DETAIL_QUEUE.sent.clear()  # lost, as if killed at the CPU limit
    h.env.DB.db.execute(
        "UPDATE analyses SET detail_status = 'running', "
        "detail_requested_at = '2020-01-01T00:00:00+00:00'"
    )
    assert h.call("POST", f"/api/analyses/{aid}/detail").json()["queued"] == 1
    assert h.env.DETAIL_QUEUE.sent == [{"id": aid}]


def test_pending_analysis_has_no_detail(h):
    csv = "site,lat,lon\nA,{lat},{lon}\n".format(**_start())
    batch = h.call("POST", "/api/batches", {"csv": csv}).json()
    resp = h.call("POST", f"/api/batches/{batch['id']}/detail")
    assert resp.status == 409
    aid = batch["analyses"][0]["id"]
    assert h.call("POST", f"/api/analyses/{aid}/detail").status == 409


def test_batch_details_and_delete(h):
    start = _start()
    csv = "site,lat,lon\nA,{lat},{lon}\nB,{lat},{lon}\nC,10,10\n".format(**start)
    batch = h.call("POST", "/api/batches", {"csv": csv, "radius_m": 2500}).json()
    for row in batch["analyses"]:
        h.call("POST", f"/api/analyses/{row['id']}/run")

    resp = h.call("POST", f"/api/batches/{batch['id']}/detail")
    assert resp.status == 202
    assert resp.json()["queued"] == 2  # C failed, so it has no result
    h.deliver()
    rows = h.call("GET", f"/api/batches/{batch['id']}").json()["analyses"]
    assert [r["detail"] and r["detail"]["status"] for r in rows] == ["done", "done", None]
    assert len(h.env.DETAILS.objects) == 2

    h.call("DELETE", f"/api/batches/{batch['id']}")
    assert h.env.DETAILS.objects == {}


def test_message_for_a_deleted_analysis_is_dropped(h):
    aid = h.call("POST", "/api/analyses", _start()).json()["id"]
    h.call("POST", f"/api/analyses/{aid}/detail")
    h.call("DELETE", f"/api/analyses/{aid}")
    [message] = h.deliver()
    assert message.outcome == "ack"
    assert h.env.DETAILS.objects == {}


def test_malformed_message_is_dropped(h):
    message = FakeMessage("not json")
    asyncio.run(h.worker.queue(SimpleNamespace(messages=[message])))
    assert message.outcome == "ack"
