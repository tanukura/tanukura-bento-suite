"""M3.5 close-out regression tests: nested percent-encoding in proxy paths and extended secret scrubbing."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from tanukura_bento.gateway.proxy import _reject_unsafe_proxy_path
from tanukura_bento.storage.sqlite_kit import scrub_telemetry_payload
from tanukura_bento.telemetry import scrub_telemetry_value


@pytest.mark.parametrize(
    "path",
    [
        "%252e%252e/etc",
        "a/%252e%252e/b",
        "a%255cb",
        "a%2500b",
        "%25252e%25252e/x",
        "../x",
        "a\\b",
    ],
)
def test_proxy_rejects_nested_encoded_traversal(path: str) -> None:
    with pytest.raises(HTTPException) as exc:
        _reject_unsafe_proxy_path(path)
    assert exc.value.status_code == 400


def test_proxy_rejects_excessive_nesting() -> None:
    with pytest.raises(HTTPException):
        _reject_unsafe_proxy_path("%252525252573")


@pytest.mark.parametrize("path", ["health", "api/v1/items", "a/b.txt", "models/qwen%20x"])
def test_proxy_allows_clean_paths(path: str) -> None:
    _reject_unsafe_proxy_path(path)


def test_scrub_redacts_new_secret_key_names() -> None:
    out = scrub_telemetry_payload({"credential": "x", "access_key": "y", "AccessKey": "z", "ok": 1})
    assert out["credential"] == out["access_key"] == out["AccessKey"] == "[REDACTED]"
    assert out["ok"] == 1


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "hunter2secret"}',
        "password=hunter2secret",
        '"access_key": "AKIAEXAMPLE1234"',
        "credential: abcd1234",
        '"passwd":"abcd1234"',
    ],
)
def test_scrub_redacts_inline_secrets(text: str) -> None:
    out = scrub_telemetry_value(text)
    assert "hunter2secret" not in out and "AKIAEXAMPLE1234" not in out and "abcd1234" not in out
    assert "[REDACTED]" in out
