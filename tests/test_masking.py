from __future__ import annotations

import copy
import json
import logging
import sys
import time
from typing import Any, Dict, Optional

import pytest

from tailcove import TailcoveHandler
from tailcove.masking import is_secret_key, mask_context, mask_text, normalize_secret_keys

from helpers import make_record


# The shared vectors every Tailcove client passes, word for word.

SECRET_VECTORS = [
    ("GET /reset?email=a&token=abc123&x=1", "GET /reset?email=a&token=[redacted]&x=1"),
    ("level=info db_password=hunter2 user=ada", "level=info db_password=[redacted] user=ada"),
    ('{"user":"ada","password":"hunter 2","ok":true}', '{"user":"ada","password":"[redacted]","ok":true}'),
    ('{"api_key": 12345, "n": 1}', '{"api_key": [redacted], "n": 1}'),
    ('{"secret":"a\\"b","n":1}', '{"secret":"[redacted]","n":1}'),
    ("Authorization: Bearer abc.def", "Authorization: [redacted]"),
    ("Cookie: session=abc; theme=dark", "Cookie: [redacted]; theme=dark"),
    ("X-Api-Key: k_123", "X-Api-Key: [redacted]"),
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG", "AWS_SECRET_ACCESS_KEY=[redacted]"),
    ("password: too short", "password: too short"),
    ("max_tokens=300 token_count=12", "max_tokens=300 token_count=12"),
    ("notpassword=1 xpassword", "notpassword=[redacted] xpassword"),
]

KEY_VECTORS = [
    ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.c2lnbmF0dXJl.", "jwt [key]."),
    ("eyJhbGciOiJub25lIn0.eyJzdWIiOiIxMjM0NSJ9.", "[key]"),
    ("key AKIAIOSFODNN7EXAMPLE used", "key [key] used"),
    ("sk_live_51Hx2abcDEF123ghiJKL and whsec_abcdefghij1234567890XYZ", "[key] and [key]"),
    ("ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789", "[key]"),
    ("github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyzABCDEFGHIJ", "[key]"),
    ("xoxb-1234567890-abcdefghij", "[key]"),
    ("AIzaSyA1234567890abcdefghijklmnopqrstuv", "[key]"),
    (
        "k=-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nIBAAK\n-----END RSA PRIVATE KEY----- done",
        "k=[key] done",
    ),
    (
        "-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----",
        "-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----",
    ),
    ("pk_live_51Hx2abcDEF123ghiJKL", "pk_live_51Hx2abcDEF123ghiJKL"),
    ("eyJ is not a token, AKIA too short, sk_live_x", "eyJ is not a token, AKIA too short, sk_live_x"),
]

CONTEXT_MESSAGE = "GET /login?token=abc123"
CONTEXT_IN = (
    '{"request":{"headers":{"Authorization":"Bearer abc","Accept":"json"},"cookies":{"sid":"x","theme":"dark"}},'
    '"user":{"id":7,"DB_PASSWORD":1234,"has_password":true,"api_key":null},'
    '"note":"key sk_live_51Hx2abcDEF123ghiJKL here","max_tokens":300}'
)
CONTEXT_OUT = (
    '{"request":{"headers":{"Authorization":"[redacted]","Accept":"json"},"cookies":"[redacted]"},'
    '"user":{"id":7,"DB_PASSWORD":"[redacted]","has_password":true,"api_key":null},'
    '"note":"key [key] here","max_tokens":300}'
)


@pytest.mark.parametrize("text, expected", SECRET_VECTORS)
def test_masks_the_value_after_a_secret_key(text: str, expected: str):
    assert mask_text(text) == expected


@pytest.mark.parametrize(
    "text",
    ["GET /reset?token=[redacted]&x=1", "api_key=[key] next", '{"password":"[redacted]"}', "Authorization: [redacted]"],
)
def test_leaves_values_that_are_already_masked(text: str):
    assert mask_text(text) == text


@pytest.mark.parametrize("text", [vector[0] for vector in SECRET_VECTORS + KEY_VECTORS] + [CONTEXT_MESSAGE])
def test_masking_twice_changes_nothing(text: str):
    once = mask_text(text)

    assert mask_text(once) == once


def test_masking_a_context_twice_changes_nothing():
    once = mask_context(json.loads(CONTEXT_IN))

    assert mask_context(once) == once


@pytest.mark.parametrize("text, expected", KEY_VECTORS)
def test_masks_credentials_known_by_their_shape(text: str, expected: str):
    assert mask_text(text) == expected


@pytest.mark.parametrize(
    "key",
    ["password", "DB_PASSWORD", "x-api-key", "apiKey", "aws.secret_access_key", "Set-Cookie", "csrf_token",
     "client_secret", "privateKey", "pwd", "cookies"],
)
def test_knows_keys_that_name_a_secret(key: str):
    assert is_secret_key(key)


@pytest.mark.parametrize(
    "key",
    ["max_tokens", "token_count", "password_changed_at", "user", "secretary", "tokens", "has_password_reset", "",
     "session_id", "sessionId",
     "x" * 57 + "password"],
)
def test_leaves_ordinary_keys_alone(key: str):
    assert not is_secret_key(key)


def test_masks_the_shared_context_case():
    context = json.loads(CONTEXT_IN)

    assert mask_text(CONTEXT_MESSAGE) == "GET /login?token=[redacted]"
    assert mask_context(context) == json.loads(CONTEXT_OUT)


def test_never_changes_the_callers_context():
    context = json.loads(CONTEXT_IN)
    original = copy.deepcopy(context)

    mask_context(context)

    assert context == original


def test_walks_lists_and_masks_their_strings():
    context = {"args": ["token=abc", {"password": "x"}, ("AKIAIOSFODNN7EXAMPLE", 3)]}

    assert mask_context(context) == {"args": ["token=[redacted]", {"password": "[redacted]"}, ["[key]", 3]]}


def test_masks_the_text_of_values_that_are_not_plain_json():
    class Request:
        def __str__(self) -> str:
            return "GET /cb?token=abc123"

    assert mask_context({"request": Request()}) == {"request": "GET /cb?token=[redacted]"}


def test_leaves_containers_deeper_than_the_cap_as_they_are():
    levels = []
    node: Dict[str, Any] = {"password": "x"}
    for _ in range(39):
        levels.append(node)
        node = {"password": "x", "next": node}
    levels.append(node)
    levels.reverse()  # levels[0] is the top, level 1

    masked = mask_context(levels[0])

    walked = masked
    for _ in range(31):
        assert walked["password"] == "[redacted]"
        walked = walked["next"]

    # Level 32 is still walked; level 33 is the caller's own dict, untouched.
    assert walked["password"] == "[redacted]"
    assert walked["next"] is levels[32]
    assert levels[32]["password"] == "x"


def test_secret_keys_option_masks_extra_names_in_context_and_text():
    extra = normalize_secret_keys(["customer_ssn"])

    assert mask_context({"customer_ssn": "123-45-6789", "customer": "ada"}, extra) == {
        "customer_ssn": "[redacted]",
        "customer": "ada",
    }
    assert mask_text("lookup customer-ssn=123-45-6789 done", extra) == "lookup customer-ssn=[redacted] done"
    assert mask_text("customer_ssn=1", normalize_secret_keys(None)) == "customer_ssn=1"


def test_a_single_string_counts_as_one_secret_key():
    assert normalize_secret_keys("customer_ssn") == frozenset({"customerssn"})


@pytest.mark.parametrize(
    "hostile",
    [
        "password=" * 25_000,
        '"token": "' * 20_000,
        "eyJ" * 70_000,
        "-----BEGIN " * 20_000,
        "-----BEGIN RSA PRIVATE KEY-----" * 7_000,
        "eyJ" + "a." * 100_000,
        "xoxb-" * 40_000,
        "a" * 200_000 + "_password=x",
        'token="' + "a" * 200_000,
        "Authorization: " * 15_000,
    ],
    ids=["password", "quoted-token", "eyJ", "begin", "key-blocks", "jwt-dots", "slack", "long-word", "unclosed",
         "headers"],
)
def test_hostile_input_finishes_quickly(hostile: str):
    started = time.perf_counter()
    mask_text(hostile, normalize_secret_keys(["customer_ssn"]))
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5


# Through the handler.


def _ship(server, record: logging.LogRecord, **options: Any) -> Optional[Dict[str, Any]]:
    handler = TailcoveHandler(token="t", endpoint=server.endpoint, **options)
    handler.emit(record)
    handler.flush()
    handler.close()

    return server.lines()[0] if server.requests else None


def test_handler_masks_the_message_and_context_by_default(server):
    line = _ship(server, make_record(message=CONTEXT_MESSAGE, extra=json.loads(CONTEXT_IN)))

    assert line is not None
    assert line["message"] == "GET /login?token=[redacted]"
    assert line["context"] == json.loads(CONTEXT_OUT)


def test_handler_masks_exception_messages_and_trace_text(server):
    def connect() -> None:
        raise RuntimeError("could not connect to postgres://app:pw@db password=hunter2")

    try:
        connect()
    except RuntimeError:
        record = make_record(message="db down", exc_info=sys.exc_info())

    line = _ship(server, record)

    assert line is not None
    exception = line["context"]["exception"]
    assert exception["message"] == "could not connect to postgres://app:pw@db password=[redacted]"
    assert all(isinstance(frame, str) for frame in exception["trace"])
    assert "hunter2" not in json.dumps(line)


def test_handler_sends_everything_unchanged_when_masking_is_off(server):
    line = _ship(
        server,
        make_record(message=CONTEXT_MESSAGE, extra=json.loads(CONTEXT_IN)),
        mask_secrets=False,
    )

    assert line is not None
    assert line["message"] == CONTEXT_MESSAGE
    assert line["context"] == json.loads(CONTEXT_IN)


def test_handler_secret_keys_option(server):
    line = _ship(
        server,
        make_record(message="customer_ssn=123-45-6789", extra={"customer_ssn": "123-45-6789"}),
        secret_keys=["customer_ssn"],
    )

    assert line is not None
    assert line["message"] == "customer_ssn=[redacted]"
    assert line["context"] == {"customer_ssn": "[redacted]"}


def test_before_send_sees_the_masked_entry_and_can_change_it(server):
    seen = []

    def before_send(entry: Dict[str, Any]) -> Dict[str, Any]:
        seen.append(entry["message"])
        entry["context"]["release"] = "1.2.3"
        return entry

    line = _ship(server, make_record(message="token=abc"), before_send=before_send)

    assert seen == ["token=[redacted]"]
    assert line is not None
    assert line["message"] == "token=[redacted]"
    assert line["context"] == {"release": "1.2.3"}


def test_before_send_can_drop_an_entry(server):
    line = _ship(server, make_record(message="health check"), before_send=lambda entry: None)

    assert line is None
    assert server.requests == []


def test_before_send_runs_even_when_masking_is_off(server):
    line = _ship(
        server,
        make_record(message="token=abc"),
        mask_secrets=False,
        before_send=lambda entry: {**entry, "message": "changed"},
    )

    assert line is not None
    assert line["message"] == "changed"


def test_a_raising_before_send_does_not_lose_the_entry(server, capsys):
    def before_send(entry: Dict[str, Any]) -> Dict[str, Any]:
        entry["message"] = "half changed"
        raise ValueError("hook bug")

    line = _ship(server, make_record(message="token=abc", extra={"n": 1}), before_send=before_send)

    assert line is not None
    assert line["message"] == "token=[redacted]"
    assert line["context"] == {"n": 1}
    assert "hook bug" in capsys.readouterr().err


def test_a_before_send_that_returns_the_wrong_type_does_not_lose_the_entry(server, capsys):
    line = _ship(server, make_record(message="token=abc"), before_send=lambda entry: True)

    assert line is not None
    assert line["message"] == "token=[redacted]"
    assert "before_send must return a dict or None" in capsys.readouterr().err


def test_a_masking_failure_sends_a_placeholder_and_no_context(server, monkeypatch):
    import tailcove.handler as handler_module

    def broken(*args: Any) -> Any:
        raise RuntimeError("scanner bug")

    monkeypatch.setattr(handler_module, "mask_context", broken)

    line = _ship(server, make_record(message="token=abc", extra={"password": "x"}))

    assert line is not None
    assert line["message"] == "[redacted: masking failed]"
    assert line["context"] == {}


def test_handler_keeps_session_id_in_extra(server):
    line = _ship(server, make_record(message="session_id=abc123 started", extra={"session_id": "abc123"}))

    assert line is not None
    assert line["message"] == "session_id=abc123 started"
    assert line["context"] == {"session_id": "abc123"}


def test_handler_leaves_the_callers_extra_untouched(server):
    payload = {"headers": {"Authorization": "Bearer abc"}}

    _ship(server, make_record(message="hi", extra={"payload": payload}))

    assert payload == {"headers": {"Authorization": "Bearer abc"}}
