"""Workspace keys, cookies and the plan for a new workspace's sample copy."""

import hashlib
import itertools

from rbnet import workspace as ws


def test_keys_are_long_random_and_stored_only_as_a_hash():
    a, b = ws.new_key(), ws.new_key()
    assert a != b
    assert ws.valid_key(a) and a.startswith("rbw_") and len(a) == 68
    assert ws.key_hash(a) == hashlib.sha256(a.encode()).hexdigest()
    assert ws.same_key(a, a) and not ws.same_key(a, b)


def test_what_counts_as_a_key():
    assert not ws.valid_key("short")
    assert not ws.valid_key("x" * 31)
    assert ws.valid_key("x" * 32)
    assert not ws.valid_key("x" * 129)
    assert not ws.valid_key("a" * 40 + "; drop")
    assert not ws.valid_key(None)
    assert not ws.valid_key(12345)


def test_cookie_round_trip():
    key = ws.new_key()
    header = ws.set_cookie(key, secure=True)
    assert header.startswith(f"rb_workspace={key}; ")
    for flag in ("Path=/", "HttpOnly", "SameSite=Lax", "Secure", "Max-Age=34560000"):
        assert flag in header.split("; ")
    assert "Secure" not in ws.set_cookie(key, secure=False)
    # Browsers send back only the name and value, among other cookies.
    assert ws.cookie_key(f"theme=dark; rb_workspace={key}; x=1") == key
    assert ws.cookie_key("theme=dark") is None
    assert ws.cookie_key("rb_workspace=nope") is None
    assert ws.cookie_key("xrb_workspace=" + key) is None
    assert ws.cookie_key(None) is None


def test_bearer_header():
    assert ws.bearer_key(None) is None
    assert ws.bearer_key("Bearer abc") == "abc"
    assert ws.bearer_key("bearer   abc ") == "abc"
    # Present but not a bearer key: something that opens nothing.
    assert ws.bearer_key("Basic dXNlcjpwdw==") == ""
    assert ws.bearer_key("Bearer") == ""


def test_same_origin():
    url = "https://roads.example/api/analyses"
    assert ws.same_origin(url, None)
    assert ws.same_origin(url, "https://roads.example")
    assert not ws.same_origin(url, "https://evil.example")
    assert not ws.same_origin(url, "http://roads.example")
    assert not ws.same_origin(url, "https://roads.example:8443")
    assert not ws.same_origin(url, "null")
    assert ws.same_origin("http://localhost:8787/api/batches", "http://localhost:8787")


def _ids():
    counter = itertools.count(1)
    return lambda: f"new{next(counter)}"


def test_plan_seed_copies_everything_and_keeps_batches_together():
    analyses = [
        {"id": "a2", "batch_id": None},
        {"id": "r1", "batch_id": "b1"},
        {"id": "r2", "batch_id": "b1"},
        {"id": "a1", "batch_id": None},
    ]
    batches, copies = ws.plan_seed(analyses, [{"id": "b1"}], _ids())
    assert [b["old"] for b in batches] == ["b1"]
    assert [c["old"] for c in copies] == ["a2", "a1", "r1", "r2"]
    assert [c["batch"] for c in copies] == [None, None, batches[0]["new"], batches[0]["new"]]
    new = [c["new"] for c in copies] + [b["new"] for b in batches]
    assert len(set(new)) == len(new)


def test_plan_seed_stops_at_the_limit_without_splitting_a_batch():
    analyses = (
        [{"id": f"a{i}", "batch_id": None} for i in range(3)]
        + [{"id": f"big{i}", "batch_id": "big"} for i in range(4)]
        + [{"id": f"small{i}", "batch_id": "small"} for i in range(2)]
    )
    batches, copies = ws.plan_seed(
        analyses, [{"id": "big"}, {"id": "small"}], _ids(), max_rows=5
    )
    # The big batch does not fit after the three analyses; the small one does.
    assert [b["old"] for b in batches] == ["small"]
    assert [c["old"] for c in copies] == ["a0", "a1", "a2", "small0", "small1"]

    batches, copies = ws.plan_seed(analyses, [{"id": "big"}], _ids(), max_rows=2)
    assert batches == []
    assert [c["old"] for c in copies] == ["a0", "a1"]


def test_plan_seed_with_no_sample_data():
    assert ws.plan_seed([], [], _ids()) == ([], [])
