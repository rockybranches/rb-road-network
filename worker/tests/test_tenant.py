"""rbnet/tenant.py: reading the platform's answers and the session cookie."""

import json

import pytest
from rbnet import tenant as tn


@pytest.mark.parametrize(
    "header, token",
    [
        (None, None),
        ("", None),
        ("rb_session=abc_DEF-123", "abc_DEF-123"),
        ("other=1; rb_session=abc; rb_workspace=rbw_x", "abc"),
        ("rb_session=a; rb_session=b", None),  # two: signed out, never a choice
        ("rb_session=", None),
        ("rb_session=has space", None),
        ("rb_session=é", None),
        ("rb_session=" + "x" * 101, None),
        ("xrb_session=abc", None),
    ],
)
def test_session_token(header, token):
    assert tn.session_token(header) == token


def test_reading_who_a_session_belongs_to():
    answer = json.dumps({"user": {"id": "u1", "email": "a@example.com"}, "access": "active"})
    assert tn.read_session_answer(answer) == {"id": "u1", "email": "a@example.com", "access": "active"}
    assert tn.read_session_answer('{"user": null, "access": null}') is None
    assert tn.read_user_answer('{"access": "revoked"}') == "revoked"


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "not json",
        "[]",
        '{"user": "u1", "access": "active"}',
        '{"user": {"id": "", "email": "a"}, "access": "active"}',
        '{"user": {"id": "u1"}, "access": "active"}',
        '{"user": {"id": "u1", "email": "a"}, "access": "yes"}',
        '{"user": {"id": "u1", "email": "a"}}',
    ],
)
def test_an_answer_that_cannot_be_read_is_no_answer(answer):
    with pytest.raises(tn.BadAnswer):
        tn.read_session_answer(answer)


def test_an_unknown_access_from_for_user_is_no_answer():
    for answer in ('{"access": "maybe"}', "{}", "null"):
        with pytest.raises(tn.BadAnswer):
            tn.read_user_answer(answer)


def test_refusals_say_where_to_ask():
    for access in ("revoked", "requested", "available"):
        assert tn.PLATFORM_URL in tn.refusal(access)
