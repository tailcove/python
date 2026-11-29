"""
Masks secrets in a log entry before it leaves the process, with the same rules
and placeholders the Tailcove server uses:

- a value under a key that names a secret (``password``, ``api_key``,
  ``Authorization``, ``cookies`` and so on) becomes ``[redacted]``;
- in text, the value after such a key (``token=abc``, ``"password": "x"``,
  ``Authorization: Bearer abc``) becomes ``[redacted]``;
- credentials known by their shape (JWTs, AWS access key ids, Stripe, GitHub,
  Slack and Google keys, private key blocks) become ``[key]``.

Every scan is a single pass with bounded look-ahead, so a hostile line can't
make it slow, and each one starts with a cheap substring check so the common
line that holds nothing secret is returned untouched.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Iterable, List, Union

REDACTED = "[redacted]"
KEY = "[key]"
MASKING_FAILED = "[redacted: masking failed]"

#: Containers nested deeper than this are sent as they are.
MAX_DEPTH = 32

_MAX_KEY = 64
_MAX_SECRET = 512
_MAX_RUN = 4096
_MAX_PEM = 16384
_PEM_BEGIN = "-----BEGIN "

#: Key names (lower case, without ``-``, ``_``, ``.`` and spaces) that hold a secret whole.
_SECRET_NAMES: FrozenSet[str] = frozenset(
    {
        "pwd",
        "pass",
        "passphrase",
        "auth",
        "cookies",
        "setcookie",
        "jwt",
        "credentials",
        "credential",
        "dsn",
        "connectionstring",
    }
)

#: Key names ending in one of these hold a secret: ``db_password``, ``x-api-key``, ``csrf_token``.
_SECRET_SUFFIXES = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "privatekey",
    "secretkey",
    "accesskey",
    "secretaccesskey",
    "authorization",
    "cookie",
    "signature",
)

#: Headers that carry a credential, whose value is taken after a bare ``Name: ``.
_CREDENTIAL_HEADERS: FrozenSet[str] = frozenset(
    {"authorization", "proxyauthorization", "cookie", "setcookie", "xapikey", "apikey", "xauthtoken"}
)

#: A key that names a secret holds one of these (case aside); text with none of them has nothing for the secrets pass.
_SECRET_HINTS = (
    "pass",
    "pwd",
    "secret",
    "token",
    "key",
    "auth",
    "cookie",
    "jwt",
    "session",
    "credential",
    "dsn",
    "connection",
    "signature",
)

#: Every credential shape starts with one of these; text with none of them has nothing for the keys pass.
_KEY_PREFIXES = (
    "eyJ",
    "AKIA",
    "ASIA",
    "AGPA",
    "AIDA",
    "AROA",
    "ANPA",
    "ANVA",
    "AIPA",
    "AIza",
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "rk_test_",
    "whsec_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "xox",
)
_KEY_HINTS = _KEY_PREFIXES + (_PEM_BEGIN,)

_AWS_PREFIXES: FrozenSet[str] = frozenset({"AKIA", "ASIA", "AGPA", "AIDA", "AROA", "ANPA", "ANVA", "AIPA"})

#: Prefix and the fewest alphanumerics that must follow it.
_PREFIXED_KEYS = (
    ("sk_live_", 10),
    ("sk_test_", 10),
    ("rk_live_", 10),
    ("rk_test_", 10),
    ("whsec_", 20),
    ("ghp_", 30),
    ("gho_", 30),
    ("ghu_", 30),
    ("ghs_", 30),
    ("ghr_", 30),
)

_UPPER_OR_DIGIT: FrozenSet[str] = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")

#: A key name or a credential: a run of these characters. A single character class, so matching is linear.
_WORD_RUN = re.compile(r"[A-Za-z0-9_.\-]+")

#: An unquoted value ends at one of these (a header's value may hold brackets).
_PLAIN_VALUE = re.compile(r"[^ \t\r\n,;&\"'}\])]*")
_HEADER_VALUE = re.compile(r"[^ \t\r\n,;&\"']*")

#: Inside a quoted value, the next character that matters: the closing quote or a backslash.
_QUOTED_STOP = {'"': re.compile(r'["\\]'), "'": re.compile(r"['\\]")}

_SEPARATORS = str.maketrans("", "", "-_. ")

SecretKeys = Union[str, Iterable[str], None]


def normalize_key(key: str) -> str:
    """Lower case, without ``-``, ``_``, ``.`` and spaces: ``X-Api-Key`` becomes ``xapikey``."""
    return key.lower().replace("-", "").replace("_", "").replace(".", "").replace(" ", "")


def normalize_secret_keys(secret_keys: SecretKeys) -> FrozenSet[str]:
    """Turns the ``secret_keys`` option into normalized names. A single string counts as one name."""
    if not secret_keys:
        return frozenset()

    if isinstance(secret_keys, str):
        secret_keys = (secret_keys,)

    return frozenset(name for name in (normalize_key(str(key)) for key in secret_keys) if name)


def is_secret_key(key: str, extra: FrozenSet[str] = frozenset()) -> bool:
    """
    Whether a key names a secret, compared without case, ``-``, ``_``, ``.`` or
    spaces against whole names and endings: ``DB_PASSWORD``, ``x-api-key`` and
    ``Set-Cookie`` count, ``max_tokens`` and ``password_changed_at`` don't.
    ``extra`` holds normalized names that count as whole names too.
    """
    if not key or len(key) > _MAX_KEY:
        return False

    name = normalize_key(key)

    return name in _SECRET_NAMES or name.endswith(_SECRET_SUFFIXES) or name in extra


def mask_text(text: str, extra: FrozenSet[str] = frozenset()) -> str:
    """Runs the keys pass, then the secrets pass, over one piece of text."""
    if not text:
        return text

    return _secrets(_keys(text), extra)


def mask_context(context: Dict[Any, Any], extra: FrozenSet[str] = frozenset()) -> Dict[Any, Any]:
    """
    Returns a masked copy of a context dict; the caller's objects are never
    changed. A secret key loses its whole value (a nested dict or list too)
    unless the value is None or a bool, every other string goes through
    `mask_text`, and anything that isn't plain JSON data is turned into the
    same text the transport would send for it and masked as text.
    """
    return _walk_dict(context, 1, extra)


def _walk_dict(node: Dict[Any, Any], depth: int, extra: FrozenSet[str]) -> Dict[Any, Any]:
    masked: Dict[Any, Any] = {}

    for key, value in node.items():
        if (
            isinstance(key, str)
            and value is not None
            and not isinstance(value, bool)
            and is_secret_key(key, extra)
        ):
            masked[key] = REDACTED
        else:
            masked[key] = _mask_value(value, depth, extra)

    return masked


def _mask_value(value: Any, depth: int, extra: FrozenSet[str]) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        return mask_text(value, extra)

    if isinstance(value, (dict, list, tuple)):
        if depth >= MAX_DEPTH:
            return value

        if isinstance(value, dict):
            return _walk_dict(value, depth + 1, extra)

        return [_mask_value(item, depth + 1, extra) for item in value]

    # Sent as str(value) anyway (the transport serializes with default=str), so mask that text now.
    return mask_text(str(value), extra)


def _secrets(text: str, extra: FrozenSet[str]) -> str:
    """``key=value``, ``"key": "value"`` and ``Authorization: value`` where the key names a secret."""
    if not _has_secret_hint(text, extra):
        return text

    length = len(text)
    out: List[str] = []
    offset = 0
    i = 0
    search = _WORD_RUN.search

    while i < length:
        match = search(text, i)
        if match is None:
            break

        start, i = match.span()

        if i - start > _MAX_KEY:
            continue

        key = text[start:i]
        if not is_secret_key(key, extra):
            continue

        key_quote = text[start - 1] if start > 0 and text[start - 1] in ("\"", "'") else ""
        j = i

        if key_quote and j < length and text[j] == key_quote:
            j += 1

        while j < length and text[j] == " ":
            j += 1

        if j >= length or (text[j] != "=" and text[j] != ":"):
            continue

        colon = text[j] == ":"
        j += 1

        while j < length and text[j] == " ":
            j += 1

        quote = text[j] if j < length and text[j] in ("\"", "'") else ""
        header = normalize_key(key) in _CREDENTIAL_HEADERS

        # A colon in prose ("password: too short") is not a value; JSON, quoted values and credential headers are.
        if colon and not key_quote and not quote and not header:
            continue

        value_start = j + 1 if quote else j

        # Already masked (by an earlier pass): left exactly as it is, so masking twice changes nothing.
        if text.startswith(REDACTED, value_start):
            i = max(i, value_start + len(REDACTED))
            continue
        if text.startswith(KEY, value_start):
            i = max(i, value_start + len(KEY))
            continue

        if quote:
            value_end = _quoted_end(text, value_start, quote)
        else:
            value_end = value_start
            pattern = _PLAIN_VALUE

            if header:
                pattern = _HEADER_VALUE
                # A header's scheme word ("Bearer abc", "Basic abc") goes with its credential.
                scheme = text[value_start : value_start + 7].lower()
                if scheme.startswith("bearer "):
                    value_end += 7
                elif scheme.startswith("basic "):
                    value_end += 6

            limit = min(length, value_start + _MAX_SECRET)
            stopped = pattern.match(text, value_end, limit)
            if stopped is not None:
                value_end = stopped.end()

        value_end = min(value_end, length)

        if value_end > value_start:
            out.append(text[offset:value_start])
            out.append(REDACTED)
            offset = value_end

        i = max(i, value_end)

    if not out:
        return text

    out.append(text[offset:])

    return "".join(out)


def _quoted_end(text: str, value_start: int, quote: str) -> int:
    """Where a quoted value ends: its closing quote (a backslash escapes the next character), at most 512 characters in."""
    length = len(text)
    limit = value_start + _MAX_SECRET
    stop = _QUOTED_STOP[quote]
    k = value_start

    while k < length and k < limit:
        found = stop.search(text, k, min(length, limit))
        if found is None:
            return min(length, limit)

        k = found.start()
        if text[k] == quote:
            return k

        k += 2 if k + 1 < length else 1

    return k


def _has_secret_hint(text: str, extra: FrozenSet[str]) -> bool:
    lower = text.lower()

    for hint in _SECRET_HINTS:
        if hint in lower:
            return True

    if extra:
        # Any key that normalizes to an extra name leaves that name in the text once separators are gone.
        bare = lower.translate(_SEPARATORS)
        for name in extra:
            if name in bare:
                return True

    return False


def _keys(text: str) -> str:
    """Credentials known by their shape, and private key blocks."""
    for hint in _KEY_HINTS:
        if hint in text:
            break
    else:
        return text

    text = _pem_blocks(text)
    out: List[str] = []
    offset = 0

    for match in _WORD_RUN.finditer(text):
        start, run_end = match.span()

        if run_end - start < 16 or not text.startswith(_KEY_PREFIXES, start):
            continue

        # A full stop or a dash that ends a sentence is not part of the key.
        end = start + len(text[start:run_end].rstrip(".-"))

        # An unsigned JWT ends in its own dot (an empty signature): give it back.
        if (
            end < run_end
            and text[end] == "."
            and text.startswith("eyJ", start)
            and text.count(".", start, end) == 1
        ):
            end += 1

        if end - start <= _MAX_RUN and _is_known_key(text[start:end]):
            out.append(text[offset:start])
            out.append(KEY)
            offset = end

    if not out:
        return text

    out.append(text[offset:])

    return "".join(out)


def _is_known_key(run: str) -> bool:
    length = len(run)

    if length < 16:
        return False

    # A JWT: three base64url parts, the first two at least 10 long, the header starting eyJ ({").
    if run.startswith("eyJ"):
        parts = run.split(".")

        return (
            len(parts) == 3
            and len(parts[0]) >= 10
            and len(parts[1]) >= 10
            and _is_base64url(parts[0])
            and _is_base64url(parts[1])
            and (parts[2] == "" or _is_base64url(parts[2]))
        )

    # An AWS access key id: a four-letter kind and 16 upper-case letters or digits.
    if length == 20 and run[:4] in _AWS_PREFIXES:
        return all(char in _UPPER_OR_DIGIT for char in run[4:])

    # A Google API key: AIza and 35 more.
    if length == 39 and run.startswith("AIza"):
        return _is_base64url(run[4:])

    for prefix, minimum in _PREFIXED_KEYS:
        if run.startswith(prefix):
            rest = run[len(prefix) :]

            return len(rest) >= minimum and _is_alnum(rest)

    if run.startswith("github_pat_"):
        rest = run[11:]

        return len(rest) >= 40 and _is_alnum(rest.replace("_", ""))

    # A Slack token: xoxb-, xoxp-, xoxa-, xoxr-, xoxs-.
    if run.startswith("xox") and run[3] in "bpars" and run[4] == "-":
        return _is_alnum(run[5:].replace("-", ""))

    return False


def _is_alnum(value: str) -> bool:
    return value.isascii() and value.isalnum()


def _is_base64url(part: str) -> bool:
    return _is_alnum(part.replace("-", "").replace("_", ""))


def _pem_blocks(text: str) -> str:
    """``-----BEGIN … PRIVATE KEY-----`` up to its END line (or up to 16 KiB when it has none) becomes ``[key]``."""
    if _PEM_BEGIN not in text:
        return text

    length = len(text)
    out: List[str] = []
    offset = 0

    while True:
        begin = text.find(_PEM_BEGIN, offset)
        if begin < 0:
            break

        header_end = text.find("-----", begin + 11, begin + 11 + 80)

        if header_end < 0 or not text.endswith("PRIVATE KEY", begin, header_end):
            out.append(text[offset : begin + 11])
            offset = begin + 11
            continue

        window_start = header_end + 5
        window_end = min(length, window_start + _MAX_PEM)
        end_at = text.find("-----END ", window_start, window_end)
        close = -1 if end_at < 0 else text.find("-----", end_at + 9, window_end)
        stop = window_end if close < 0 else close + 5

        out.append(text[offset:begin])
        out.append(KEY)
        offset = stop

    if not out:
        return text

    out.append(text[offset:])

    return "".join(out)


__all__ = [
    "KEY",
    "MASKING_FAILED",
    "MAX_DEPTH",
    "REDACTED",
    "SecretKeys",
    "is_secret_key",
    "mask_context",
    "mask_text",
    "normalize_key",
    "normalize_secret_keys",
]
