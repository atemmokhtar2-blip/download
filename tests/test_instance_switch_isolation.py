"""Per-instance switch isolation tests (no database, no network).

The rule this file exists for: a change made for ONE copy must never be
visible on another copy, and any failure must fall back to today's behaviour.

Runs under pytest, and also standalone: `python3 tests/test_instance_switch_isolation.py`.
"""
import hashlib
import hmac
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from services import instance_switches as sw  # noqa: E402

INSTANCE_A = "8c001d65-5f7d-4e01-b1be-8077acbea892"
INSTANCE_B = "11111111-1111-1111-1111-111111111111"
SECRET = "s" * 40
BASE = "https://factory.example.test"


class _Env:
    """Temporarily set env vars and clear the cache around a test."""

    def __init__(self, fetch=None, **values):
        self.fetch = fetch or (lambda url, headers, timeout: (0, b""))
        self.values = values
        self.saved = {}
        self.saved_fetch = None

    def __enter__(self):
        self.saved_fetch = sw._fetch
        sw._fetch = self.fetch
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sw.reset_cache()
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sw._fetch = self.saved_fetch
        sw.reset_cache()
        return False


def _factory(answers):
    """A fake Factory: request id -> switch map (or a raw reply)."""
    calls = []

    def fetch(url, headers, timeout):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        request_id = url.split("request_id=", 1)[1]
        answer = answers.get(request_id, {})
        if callable(answer):
            return answer(url, headers)
        return 200, json.dumps({"instance_id": request_id, "switches": answer}).encode()

    fetch.calls = calls
    return fetch


def test_missing_configuration_reads_as_off():
    for env in ({"FACTORY_BASE_URL": None, "FACTORY_SERVICE_SECRET": SECRET},
                {"FACTORY_BASE_URL": BASE, "FACTORY_SERVICE_SECRET": None},
                {"FACTORY_BASE_URL": BASE, "FACTORY_SERVICE_SECRET": "short"}):
        with _Env(**env):
            fetch = _factory({INSTANCE_A: {"second_button": "on"}})
            assert sw.read_switches(INSTANCE_A, fetch=fetch) == {}
            assert fetch.calls == [], "must not call the Factory without config"


def test_malformed_request_id_reads_as_off():
    with _Env(FACTORY_BASE_URL=BASE, FACTORY_SERVICE_SECRET=SECRET):
        fetch = _factory({})
        for bad in ("", "nope", "8c001d65", "../../etc/passwd", None):
            assert sw.read_switches(bad, fetch=fetch) == {}
            assert sw.switch_enabled("second_button", bad) is False
        assert fetch.calls == []


def test_signed_request_matches_the_factory_scheme():
    with _Env(FACTORY_BASE_URL=BASE, FACTORY_SERVICE_SECRET=SECRET):
        fetch = _factory({INSTANCE_A: {"second_button": "on"}})
        assert sw.read_switches(INSTANCE_A, fetch=fetch, now=1796740000.0) == {"second_button": "on"}
        call = fetch.calls[0]
        assert call["url"] == f"{BASE}/api/instance-switches?request_id={INSTANCE_A}"
        assert call["headers"]["x-factory-timestamp"] == "1796740000000"
        expected = hmac.new(
            SECRET.encode(),
            ("1796740000000" + "\n" + "GET" + "\n" + "/api/instance-switches" + "\n").encode(),
            hashlib.sha256,
        ).hexdigest()
        assert call["headers"]["x-factory-signature"] == expected


def test_every_failure_reads_as_off():
    failures = {
        "server_error": lambda url, headers: (500, b""),
        "network_error": lambda url, headers: (0, b""),
        "not_json": lambda url, headers: (200, b"<html>nope</html>"),
        "list_body": lambda url, headers: (200, b"[]"),
        "switches_not_object": lambda url, headers: (200, b'{"switches": "on"}'),
        "missing_switches": lambda url, headers: (200, b'{"instance_id": "x"}'),
        "non_string_value": lambda url, headers: (200, b'{"switches": {"second_button": true}}'),
        "bad_key": lambda url, headers: (200, b'{"switches": {"SECOND BUTTON": "on"}}'),
        "empty_value": lambda url, headers: (200, b'{"switches": {"second_button": "  "}}'),
    }
    with _Env(FACTORY_BASE_URL=BASE, FACTORY_SERVICE_SECRET=SECRET):
        for name, answer in failures.items():
            fetch = _factory({INSTANCE_A: answer})
            assert sw.read_switches(INSTANCE_A, fetch=fetch) == {}, name
            assert sw.switch_enabled("second_button", INSTANCE_A) is False, name


def test_one_instances_switch_never_reaches_another():
    answers = {INSTANCE_A: {"second_button": "on"}, INSTANCE_B: {}}
    with _Env(fetch=_factory(answers), FACTORY_BASE_URL=BASE, FACTORY_SERVICE_SECRET=SECRET):
        fetch = sw._fetch
        assert sw.switch_enabled("second_button", INSTANCE_A) is True
        assert sw.switch_enabled("second_button", INSTANCE_B) is False
        assert sw.switches_for_request(INSTANCE_B) == {}
        # The off instance's payload is exactly what it was before the change.
        assert sw.switches_for_request(INSTANCE_B) == sw.NO_SWITCHES
        # Cached per instance, never shared: two reads, two different answers.
        assert len(fetch.calls) == 2


def test_cache_is_per_instance_and_expires():
    answers = {INSTANCE_A: {"second_button": "on"}, INSTANCE_B: {}}
    with _Env(fetch=_factory(answers), FACTORY_BASE_URL=BASE, FACTORY_SERVICE_SECRET=SECRET):
        fetch = sw._fetch
        sw.switch_enabled("second_button", INSTANCE_A)
        sw.switch_enabled("second_button", INSTANCE_A)
        assert len(fetch.calls) == 1, "second read inside the TTL is cached"
        sw.switch_enabled("second_button", INSTANCE_B)
        assert len(fetch.calls) == 2
        assert sw.switch_enabled("second_button", INSTANCE_B) is False
        saved_ttl = sw.CACHE_TTL_SECONDS
        sw.CACHE_TTL_SECONDS = 0.0
        try:
            sw.switch_enabled("second_button", INSTANCE_A)
            assert len(fetch.calls) == 3, "expired cache refetches"
        finally:
            sw.CACHE_TTL_SECONDS = saved_ttl


def test_instance_without_a_switch_behaves_exactly_as_before():
    """No configuration at all — the shipped default — means everything off."""
    with _Env(FACTORY_BASE_URL=None, FACTORY_SERVICE_SECRET=None):
        assert sw.switches_for_request(INSTANCE_A) == {}
        assert sw.switch_enabled("second_button", INSTANCE_A) is False
        assert sw.NO_SWITCHES == {}


if __name__ == "__main__":
    failures = 0
    for name, test in sorted(globals().items()):
        if name.startswith("test_") and callable(test):
            try:
                test()
                print(f"ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    print("failed" if failures else "all passed")
    sys.exit(1 if failures else 0)
