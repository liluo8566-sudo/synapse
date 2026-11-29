"""Tests for synapse_wx.usage.UsageClient."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import pytest

from synapse_core.usage import (
    USAGE_URL,
    SnapshotUsageClient,
    Usage,
    UsageClient,
    save_snapshot_from_rate_limit_event,
)

_SAMPLE_BODY = json.dumps(
    {
        "five_hour": {
            "utilization": 42.0,
            "resets_at": "2026-06-02T19:00:00+00:00",
        },
        "seven_day": {
            "utilization": 17.0,
            "resets_at": "2026-06-04T17:00:00+00:00",
        },
        "extra_usage": None,
    }
).encode()


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _Http:
    def __init__(self, responses: list[tuple[int, bytes]]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append((url, headers))
        if not self._responses:
            raise AssertionError("unexpected extra HTTP call")
        return self._responses.pop(0)


# ── happy path ─────────────────────────────────────────────────────


def test_fetch_parses_200_and_caches() -> None:
    clock = _Clock()
    http = _Http([(200, _SAMPLE_BODY)])
    c = UsageClient(
        clock=clock,
        ttl_sec=300,
        http_get=http,
        token_loader=lambda: "tok",
    )
    usage = c.fetch()
    assert isinstance(usage, Usage)
    assert usage.five_hour_pct == 42.0
    assert usage.seven_day_pct == 17.0
    assert usage.five_hour_resets_at_unix is not None
    assert len(http.calls) == 1
    url, headers = http.calls[0]
    assert url == USAGE_URL
    assert headers["Authorization"] == "Bearer tok"
    assert headers["anthropic-beta"] == "oauth-2025-04-20"


def test_cache_hit_within_ttl_skips_http() -> None:
    clock = _Clock()
    http = _Http([(200, _SAMPLE_BODY)])
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: "tok"
    )
    first = c.fetch()
    clock.t += 100  # < ttl
    second = c.fetch()
    assert first is second
    assert len(http.calls) == 1  # no refresh


def test_cache_expired_refetches() -> None:
    clock = _Clock()
    second_body = _SAMPLE_BODY.replace(b"42.0", b"55.0")
    http = _Http([(200, _SAMPLE_BODY), (200, second_body)])
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: "tok"
    )
    first = c.fetch()
    clock.t += 400  # > ttl
    second = c.fetch()
    assert first is not None and second is not None
    assert first.five_hour_pct == 42.0
    assert second.five_hour_pct == 55.0
    assert len(http.calls) == 2


# ── failure modes ─────────────────────────────────────────────────


def test_429_returns_stale_cache(caplog) -> None:
    clock = _Clock()
    http = _Http([(200, _SAMPLE_BODY), (429, b"{}")])
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: "tok"
    )
    good = c.fetch()
    clock.t += 400
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        stale = c.fetch()
    assert stale is good  # served from cache
    assert any("http 429" in r.message.lower() for r in caplog.records)


def test_429_with_no_cache_returns_none(caplog) -> None:
    clock = _Clock()
    http = _Http([(429, b"{}")])
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: "tok"
    )
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        assert c.fetch() is None
    assert any("http 429" in r.message.lower() for r in caplog.records)


def test_network_error_returns_none(caplog) -> None:
    clock = _Clock()

    def boom(_url: str, _headers: dict[str, str]) -> tuple[int, bytes]:
        raise OSError("connection refused")

    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=boom, token_loader=lambda: "tok"
    )
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        assert c.fetch() is None
    assert any("http error" in r.message.lower() for r in caplog.records)


def test_missing_token_returns_none_with_warning(caplog) -> None:
    clock = _Clock()
    http = _Http([])  # never reached
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: None
    )
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        assert c.fetch() is None
    assert any("no oauth token" in r.message.lower() for r in caplog.records)
    assert http.calls == []


def test_bad_json_returns_stale(caplog) -> None:
    clock = _Clock()
    http = _Http([(200, _SAMPLE_BODY), (200, b"not json")])
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: "tok"
    )
    good = c.fetch()
    clock.t += 400
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        result = c.fetch()
    assert result is good
    assert any("bad json" in r.message.lower() for r in caplog.records)


def test_token_loader_raises_returns_none(caplog) -> None:
    clock = _Clock()
    http = _Http([])

    def boom() -> str | None:
        raise RuntimeError("keychain locked")

    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=boom
    )
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        assert c.fetch() is None
    assert any("token load failed" in r.message.lower() for r in caplog.records)


def test_partial_response_one_window_null() -> None:
    clock = _Clock()
    body = json.dumps(
        {
            "five_hour": {"utilization": 12.0, "resets_at": "2026-06-02T19:00:00+00:00"},
            "seven_day": None,
        }
    ).encode()
    http = _Http([(200, body)])
    c = UsageClient(
        clock=clock, ttl_sec=300, http_get=http, token_loader=lambda: "tok"
    )
    usage = c.fetch()
    assert usage is not None
    assert usage.five_hour_pct == 12.0
    assert usage.seven_day_pct is None
    assert usage.seven_day_resets_at_unix is None


# ── SnapshotUsageClient ───────────────────────────────────────────

_NOW = datetime(2026, 11, 29, 14, 0, tzinfo=UTC).timestamp()


def _unix(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp())


def test_snapshot_valid_file_parses_windows_and_capture_time(tmp_path) -> None:
    path = tmp_path / "rl.json"
    path.write_text(
        json.dumps(
            {
                "five_hour": {"utilization": 32.0, "resets_at": "2026-12-01T16:10:00+00:00"},
                "seven_day": {"utilization": 20.0, "resets_at": "2026-12-05T13:00:00+00:00"},
                "captured_at": "2026-11-29T13:14:05+00:00",
            }
        )
    )
    c = SnapshotUsageClient(path, clock=lambda: _NOW)
    assert c.fetch() == Usage(
        five_hour_pct=32.0,
        seven_day_pct=20.0,
        five_hour_resets_at_unix=_unix(2026, 12, 1, 16, 10),
        seven_day_resets_at_unix=_unix(2026, 12, 5, 13, 0),
        captured_at_unix=_unix(2026, 11, 29, 13, 14, 5),
    )


def test_snapshot_reads_file_on_every_call(tmp_path) -> None:
    path = tmp_path / "rl.json"
    path.write_text(json.dumps({"five_hour": {"utilization": 10.0}}))
    c = SnapshotUsageClient(path, clock=lambda: _NOW)
    assert c.fetch().five_hour_pct == 10.0
    path.write_text(json.dumps({"five_hour": {"utilization": 60.0}}))
    assert c.fetch().five_hour_pct == 60.0


def test_snapshot_missing_file_returns_none(tmp_path) -> None:
    c = SnapshotUsageClient(tmp_path / "absent.json", clock=lambda: _NOW)
    assert c.fetch() is None


@pytest.mark.parametrize("body", [b"{not json", b"", b"[1, 2]", b'"text"', b"\x80\x81"])
def test_snapshot_corrupt_file_returns_none(tmp_path, caplog, body: bytes) -> None:
    path = tmp_path / "rl.json"
    path.write_bytes(body)
    c = SnapshotUsageClient(path, clock=lambda: _NOW)
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        assert c.fetch() is None
    assert any("usage snapshot" in r.message for r in caplog.records)


def test_snapshot_partial_windows(tmp_path) -> None:
    path = tmp_path / "rl.json"
    path.write_text(
        json.dumps(
            {
                "five_hour": {"resets_at": "2026-12-01T16:10:00+00:00"},
                "seven_day": {"utilization": 20.0},
            }
        )
    )
    usage = SnapshotUsageClient(path, clock=lambda: _NOW).fetch()
    assert usage is not None
    assert usage.five_hour_pct is None
    assert usage.five_hour_resets_at_unix == _unix(2026, 12, 1, 16, 10)
    assert usage.seven_day_pct == 20.0
    assert usage.seven_day_resets_at_unix is None
    assert usage.captured_at_unix is None


def test_snapshot_past_resets_at_reports_zero(tmp_path) -> None:
    path = tmp_path / "rl.json"
    path.write_text(
        json.dumps(
            {
                "five_hour": {"utilization": 88.0, "resets_at": "2026-11-29T13:00:00+00:00"},
                "seven_day": {"utilization": 20.0, "resets_at": "2026-12-05T13:00:00+00:00"},
            }
        )
    )
    usage = SnapshotUsageClient(path, clock=lambda: _NOW).fetch()
    assert usage is not None
    assert usage.five_hour_pct == 0.0
    assert usage.seven_day_pct == 20.0


@pytest.mark.parametrize(
    ("captured_at", "expected"),
    [
        ("2026-11-29T13:14:05+00:00", _unix(2026, 11, 29, 13, 14, 5)),
        ("not a time", None),
        (1234, None),
        (None, None),
    ],
)
def test_snapshot_captured_at_parsing(tmp_path, captured_at, expected) -> None:
    path = tmp_path / "rl.json"
    path.write_text(json.dumps({"five_hour": {"utilization": 5.0}, "captured_at": captured_at}))
    usage = SnapshotUsageClient(path, clock=lambda: _NOW).fetch()
    assert usage is not None
    assert usage.captured_at_unix == expected
    assert usage.five_hour_pct == 5.0


# ── save_snapshot_from_rate_limit_event ───────────────────────────

_EVENT_NOW = _unix(2026, 11, 29, 13, 14, 5) + 0.7  # captured_at truncates to seconds
_EVENT = {
    "type": "rate_limit_event",
    "rate_limit_info": {
        "status": "allowed",
        "resetsAt": 1795968600,
        "rateLimitType": "five_hour",
        "unifiedWindows": {
            "five_hour": {"utilization": 0.49, "resetsAt": 1795968600, "status": "allowed"},
            "seven_day": {"utilization": 0.22, "resetsAt": 1796464800, "status": "allowed"},
        },
    },
    "uuid": "u-1",
    "session_id": "s-1",
}
_EVENT_SNAPSHOT = {
    "five_hour": {"utilization": 49.0, "resets_at": "2026-11-29T16:10:00+00:00"},
    "seven_day": {"utilization": 22.0, "resets_at": "2026-12-05T10:00:00+00:00"},
    "captured_at": "2026-11-29T13:14:05+00:00",
}


def test_event_writes_percent_iso_resets_and_capture_time(tmp_path) -> None:
    path = tmp_path / "state" / "rl.json"
    save_snapshot_from_rate_limit_event(_EVENT, path=path, clock=lambda: _EVENT_NOW)
    assert json.loads(path.read_text()) == _EVENT_SNAPSHOT


def test_event_flat_info_dict_accepted(tmp_path) -> None:
    path = tmp_path / "rl.json"
    save_snapshot_from_rate_limit_event(
        _EVENT["rate_limit_info"], path=path, clock=lambda: _EVENT_NOW
    )
    assert json.loads(path.read_text()) == _EVENT_SNAPSHOT


def test_event_missing_unified_windows_writes_nothing(tmp_path) -> None:
    path = tmp_path / "rl.json"
    save_snapshot_from_rate_limit_event(
        {"rate_limit_info": {"resetsAt": 1795968600, "rateLimitType": "five_hour"}},
        path=path,
        clock=lambda: _EVENT_NOW,
    )
    assert not path.exists()


def test_event_partial_windows(tmp_path) -> None:
    path = tmp_path / "rl.json"
    event = {
        "unifiedWindows": {
            "five_hour": {"status": "allowed"},  # no utilization: unusable
            "seven_day": {"utilization": 0.5},  # no resetsAt: no resets_at key
        }
    }
    save_snapshot_from_rate_limit_event(event, path=path, clock=lambda: _EVENT_NOW)
    assert json.loads(path.read_text()) == {
        "seven_day": {"utilization": 50.0},
        "captured_at": "2026-11-29T13:14:05+00:00",
    }


@pytest.mark.parametrize("util", [True, False, "0.5", None])
def test_event_unusable_utilization_writes_nothing(tmp_path, util) -> None:
    path = tmp_path / "rl.json"
    event = {
        "unifiedWindows": {
            "five_hour": {"utilization": util},
            "seven_day": {"utilization": util},
        }
    }
    save_snapshot_from_rate_limit_event(event, path=path, clock=lambda: _EVENT_NOW)
    assert not path.exists()


@pytest.mark.parametrize(
    "existing_captured_at",
    ["2026-11-29T13:14:05+00:00", "2026-11-29T13:15:00+00:00"],  # same second, future
)
def test_freshness_guard_keeps_same_or_newer_file(tmp_path, existing_captured_at) -> None:
    path = tmp_path / "rl.json"
    existing = {"five_hour": {"utilization": 10.0}, "captured_at": existing_captured_at}
    path.write_text(json.dumps(existing))
    save_snapshot_from_rate_limit_event(_EVENT, path=path, clock=lambda: _EVENT_NOW)
    assert json.loads(path.read_text()) == existing


def test_freshness_guard_overwrites_older_file(tmp_path) -> None:
    path = tmp_path / "rl.json"
    path.write_text(
        json.dumps({"five_hour": {"utilization": 10.0}, "captured_at": "2026-11-29T13:13:05+00:00"})
    )
    save_snapshot_from_rate_limit_event(_EVENT, path=path, clock=lambda: _EVENT_NOW)
    assert json.loads(path.read_text()) == _EVENT_SNAPSHOT


def test_corrupt_existing_file_is_overwritten(tmp_path) -> None:
    path = tmp_path / "rl.json"
    path.write_text("{garbage")
    save_snapshot_from_rate_limit_event(_EVENT, path=path, clock=lambda: _EVENT_NOW)
    assert json.loads(path.read_text()) == _EVENT_SNAPSHOT


def test_write_leaves_no_tmp_file(tmp_path) -> None:
    path = tmp_path / "rl.json"
    save_snapshot_from_rate_limit_event(_EVENT, path=path, clock=lambda: _EVENT_NOW)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["rl.json"]


def test_failed_replace_keeps_old_file_and_no_tmp(tmp_path, monkeypatch, caplog) -> None:
    path = tmp_path / "rl.json"
    old = {"five_hour": {"utilization": 10.0}, "captured_at": "2026-11-29T13:00:00+00:00"}
    path.write_text(json.dumps(old))

    def boom(_src, _dst):
        raise OSError("disk gone")

    monkeypatch.setattr("synapse_core.usage.os.replace", boom)
    with caplog.at_level(logging.WARNING, logger="synapse_core.usage"):
        save_snapshot_from_rate_limit_event(_EVENT, path=path, clock=lambda: _EVENT_NOW)
    assert json.loads(path.read_text()) == old
    assert sorted(p.name for p in tmp_path.iterdir()) == ["rl.json"]
    assert any("write from rate_limit_event failed" in r.message for r in caplog.records)


@pytest.mark.parametrize("event", [None, "not a dict", {"rate_limit_info": "x", "unifiedWindows": "no"}])
def test_event_never_raises(tmp_path, event) -> None:
    path = tmp_path / "rl.json"
    save_snapshot_from_rate_limit_event(event, path=path, clock=lambda: _EVENT_NOW)
    assert not path.exists()
