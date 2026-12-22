"""Part 4: timeouts, total budget, retry safety (nobody is billed twice), in-flight waiting, circuit breaker."""

import threading
import time

import httpx
import pytest

from common import registry
from tests.helpers import assert_envelope

PC = "27BRKN2014PC481"
FOUND = {"state": "DONE", "entity": {"EntityName": "QUORVIN TEXTILES PRIVATE LIMITED", "IncorpDate": "17/03/2014",
                                     "EntityStatus": "LIVE"}}
HDR = {"X-Org-Id": "org_demo"}


def post(client, sub=None, reg=PC):
    return client.post("/v1/validate", json={"registration_number": reg},
                       headers={**HDR, **({"X-Submission-Id": sub} if sub else {})})


def billed_total(client):
    return client.get("/v1/billing", headers=HDR).json()["total"]


class FakeClock:
    """Drives registry.monotonic / registry.sleep so budget and breaker tests need no real waiting."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.sleeps: list[float] = []
        monkeypatch.setattr(registry, "monotonic", lambda: self.now)
        monkeypatch.setattr(registry, "sleep", self._sleep)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


# ---- timeouts ----------------------------------------------------------------------------------------
def test_attempt_timeout_is_3_5_seconds(wrapper_with_handler):
    seen = []

    def handler(req):
        seen.append(req.extensions["timeout"])
        return httpx.Response(200, json=FOUND)

    client, _ = wrapper_with_handler(handler)
    post(client)
    assert seen[0]["read"] == 3.5 and seen[0]["connect"] == 3.5


def test_provider_timeout_is_504_free_and_never_retried(wrapper_with_handler):
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow", request=req)

    client, _ = wrapper_with_handler(handler)
    assert_envelope(post(client), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert len(calls) == 1, "a timed-out lookup may already be billed upstream and its key is not stored: never retry it"
    assert billed_total(client) == "0.00"


def test_timeout_is_not_remembered_so_a_repeat_can_succeed(wrapper_with_handler):
    answers = iter([httpx.ReadTimeout("slow"), httpx.Response(200, json=FOUND)])

    def handler(req):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    client, _ = wrapper_with_handler(handler)
    assert_envelope(post(client, "s"), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert_envelope(post(client, "s"), http_status=200, error_code=None, billed=True)


def test_connect_error_is_retried_then_502(wrapper_with_handler):
    calls = []

    def handler(req):
        calls.append(1)
        raise httpx.ConnectError("refused", request=req)

    client, _ = wrapper_with_handler(handler)
    assert_envelope(post(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == registry.MAX_ATTEMPTS


# ---- total budget ------------------------------------------------------------------------------------
def test_total_budget_caps_every_attempt_timeout(wrapper_with_handler, monkeypatch):
    clock = FakeClock(monkeypatch)
    timeouts = []

    def handler(req):
        timeouts.append(req.extensions["timeout"]["read"])
        clock.now += 4.0                       # each attempt burns 4s of the 11s budget
        return httpx.Response(503, text="down")

    client, _ = wrapper_with_handler(handler)
    r = post(client)
    assert_envelope(r, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert timeouts[0] == 3.5
    assert all(t > 0 for t in timeouts) and timeouts == sorted(timeouts, reverse=True)
    assert timeouts[-1] < 3.5, "the last attempt must be clipped to what is left of the 11s budget"
    assert clock.now - 1000.0 <= registry.TOTAL_BUDGET + 4.0   # never starts an attempt it has no time for


def test_budget_exhausted_stops_retrying(wrapper_with_handler, monkeypatch):
    clock = FakeClock(monkeypatch)
    calls = []

    def handler(req):
        calls.append(1)
        clock.now += 12.0
        return httpx.Response(503, text="down")

    client, _ = wrapper_with_handler(handler)
    assert_envelope(post(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == 1


# ---- retry policy ------------------------------------------------------------------------------------
def test_5xx_is_retried_with_backoff_and_the_same_dedupe_key_then_succeeds(wrapper_with_handler, monkeypatch):
    clock = FakeClock(monkeypatch)
    keys, n = [], [0]

    def handler(req):
        keys.append(req.headers["x-call-id"])
        n[0] += 1
        return httpx.Response(502, json={"error": "bad gateway"}) if n[0] < 3 else httpx.Response(200, json=FOUND)

    client, _ = wrapper_with_handler(handler)
    assert_envelope(post(client, "s"), http_status=200, error_code=None, billed=True)
    assert len(keys) == 3 and len(set(keys)) == 1 and keys[0].startswith("idto-")
    assert clock.sleeps == list(registry.BACKOFF)
    assert billed_total(client) == "6.00"


def test_gives_up_after_max_attempts_and_is_free(wrapper_with_handler):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503, text="<html>down</html>")

    client, _ = wrapper_with_handler(handler)
    assert_envelope(post(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == 3 and billed_total(client) == "0.00"


@pytest.mark.parametrize("answer", [
    httpx.Response(200, json={"state": "FAILED", "code": "E214", "note": "x"}),     # deterministic failure
    httpx.Response(200, json={"state": "FAILED", "code": "E117", "note": "x"}),     # rejected number
    httpx.Response(200, json={"state": "FAILED", "code": "E388", "note": "x"}),     # throttled: billed, pointless to retry now
    httpx.Response(429, json={"state": "FAILED", "code": "E388"}, headers={"Retry-After": "3"}),
    httpx.Response(200, json=FOUND),                                                # success
    httpx.Response(200, json={"state": "DONE", "entity": None}),                    # no match
    httpx.Response(404, text="nope"),
])
def test_answers_that_must_not_be_retried_are_called_exactly_once(wrapper_with_handler, answer):
    calls = []

    def handler(req):
        calls.append(1)
        return answer

    client, _ = wrapper_with_handler(handler)
    post(client)
    assert len(calls) == 1


def test_dedupe_key_is_fresh_per_lookup_and_leaks_nothing(wrapper_with_handler):
    keys = []

    def handler(req):
        keys.append(req.headers["x-call-id"])
        return httpx.Response(200, json={"state": "DONE", "entity": None})

    client, _ = wrapper_with_handler(handler)
    post(client, "s1")
    post(client, "s1")                    # replay: no provider call at all
    post(client, "s2")
    post(client, "s3", reg="27BRKN2014PC482")
    assert len(keys) == 3 and len(set(keys)) == 3
    for k in keys:
        assert "org_demo" not in k and "s1" not in k and PC not in k


def test_retry_after_is_returned_on_throttle(wrapper_with_handler):
    client, _ = wrapper_with_handler(lambda req: httpx.Response(429, json={"state": "FAILED", "code": "E388"},
                                                                headers={"Retry-After": "7"}))
    r = post(client)
    assert_envelope(r, http_status=429, error_code="REGISTRY_THROTTLED", billed=False)
    assert r.headers["retry-after"] == "7"


# ---- every mock mode: the customer is billed iff the provider answered DONE, and the provider bills us 1:1 ----
@pytest.mark.parametrize("mode", ["normal", "ratelimit", "malformed", "outage", "flaky"])
def test_reconciliation_across_every_provider_mode(wrapper, provider, mode):
    provider.post(f"/_mode/{mode}")
    regs = ["27BRKN2014PC481", "33DNBR2017LL219", "24VRDL2019PC777", "33OKHL2014PC310", "00BRKN2014PC481",
            "29QLMR2017LL236", "07FRWD2016LL754", "19CRWN2020LL692"] * 3
    customer_billed = 0
    for i, reg in enumerate(regs):
        r = post(wrapper, sub=f"sub-{i}", reg=reg)
        body = r.json()
        assert set(body) == {"status", "error_code", "message", "data", "billed"}
        assert body["error_code"] in (None, "NO_MATCH", "MALFORMED_REQUEST", "REGISTRY_THROTTLED", "REGISTRY_FAILURE",
                                      "REGISTRY_DOWN"), body
        customer_billed += body["billed"]
    usage = provider.get("/_usage").json()["billable_calls"]
    charges = wrapper.get("/v1/billing", headers=HDR).json()["charges"]
    assert len(charges) == customer_billed                        # customer is charged exactly when billed=true
    if mode in ("normal", "flaky"):
        assert usage == customer_billed                           # provider bills us 1:1: no retry ever double-bills
    if mode == "ratelimit":
        assert customer_billed == 0 and usage <= len(regs)        # one throttled (billed) call per request, no retries
    if mode == "malformed":
        assert customer_billed == 0 and usage <= len(regs)        # one provider bill per logical lookup, not per retry
    if mode == "outage":
        assert customer_billed == 0 and usage == 0


# ---- in-flight submission ids (should-do) ------------------------------------------------------------
def _run_threads(client, n, sub="s-flight", stagger_after=None):
    out, threads = [None] * n, []

    def work(i):
        out[i] = post(client, sub)

    for i in range(n):
        t = threading.Thread(target=work, args=(i,))
        threads.append(t)
        t.start()
        if i == 0 and stagger_after is not None:
            assert stagger_after.wait(5), "first request never reached the provider"
    for t in threads:
        t.join(15)
    return out


def test_concurrent_same_submission_id_waits_and_charges_once(wrapper_with_handler):
    calls, entered = [], threading.Event()

    def handler(req):
        calls.append(1)
        entered.set()
        time.sleep(0.4)
        return httpx.Response(200, json=FOUND)

    client, _ = wrapper_with_handler(handler)
    out = _run_threads(client, 5, stagger_after=entered)
    bodies = [r.json() for r in out]
    assert all(r.status_code == 200 for r in out)
    assert len(calls) == 1
    assert [b["billed"] for b in bodies].count(True) == 1
    assert [b.get("replayed", False) for b in bodies].count(True) == 4
    assert len({str(b["data"]) for b in bodies}) == 1
    assert billed_total(client) == "6.00"


def test_waiter_makes_a_fresh_attempt_if_the_first_request_errors(wrapper_with_handler):
    entered, n = threading.Event(), [0]
    lock = threading.Lock()

    def handler(req):
        with lock:
            n[0] += 1
            k = n[0]
        entered.set()
        time.sleep(0.3)
        return httpx.Response(503, text="down") if k <= registry.MAX_ATTEMPTS else httpx.Response(200, json=FOUND)

    client, _ = wrapper_with_handler(handler)
    out = _run_threads(client, 3, sub="s-err", stagger_after=entered)
    codes = sorted(r.json()["error_code"] or "OK" for r in out)
    assert codes == ["OK", "OK", "REGISTRY_FAILURE"]
    ok = [r.json() for r in out if r.status_code == 200]
    assert sorted(b["billed"] for b in ok) == [False, True]        # one fresh attempt, one replay of it
    assert billed_total(client) == "6.00"


def test_different_submission_ids_do_not_block_each_other(wrapper_with_handler):
    def handler(req):
        time.sleep(0.3)
        return httpx.Response(200, json=FOUND)

    client, _ = wrapper_with_handler(handler)
    started = time.monotonic()
    threads = [threading.Thread(target=post, args=(client, f"s{i}")) for i in range(4)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert time.monotonic() - started < 1.0


# ---- circuit breaker (bonus) -------------------------------------------------------------------------
def test_breaker_opens_after_consecutive_failures_and_fails_fast(wrapper_with_handler, monkeypatch):
    clock = FakeClock(monkeypatch)
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503, text="down")

    client, _ = wrapper_with_handler(handler)
    for _ in range(registry.BREAKER_THRESHOLD):
        assert_envelope(post(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    before = len(calls)
    r = post(client)
    assert_envelope(r, http_status=503, error_code="REGISTRY_DOWN", billed=False)
    assert len(calls) == before, "fail fast: the provider must not be called while the breaker is open"
    assert int(r.headers["retry-after"]) >= 1
    assert billed_total(client) == "0.00"


def test_breaker_half_open_probe_closes_on_success(wrapper_with_handler, monkeypatch):
    clock = FakeClock(monkeypatch)
    healthy = [False]

    def handler(req):
        return httpx.Response(200, json=FOUND) if healthy[0] else httpx.Response(503, text="down")

    client, _ = wrapper_with_handler(handler)
    for _ in range(registry.BREAKER_THRESHOLD):
        post(client)
    assert post(client).json()["error_code"] == "REGISTRY_DOWN"
    clock.now += registry.BREAKER_COOLDOWN + 1
    healthy[0] = True
    assert_envelope(post(client, "p1"), http_status=200, error_code=None, billed=True)      # the probe
    assert_envelope(post(client, "p2"), http_status=200, error_code=None, billed=True)      # closed again


def test_breaker_half_open_probe_failure_reopens(wrapper_with_handler, monkeypatch):
    clock = FakeClock(monkeypatch)
    client, _ = wrapper_with_handler(lambda req: httpx.Response(503, text="down"))
    for _ in range(registry.BREAKER_THRESHOLD):
        post(client)
    clock.now += registry.BREAKER_COOLDOWN + 1
    assert post(client).json()["error_code"] == "REGISTRY_FAILURE"      # the probe went through and failed
    assert post(client).json()["error_code"] == "REGISTRY_DOWN"         # open again, immediately


def test_timeouts_count_towards_the_breaker(wrapper_with_handler, monkeypatch):
    FakeClock(monkeypatch)

    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    client, _ = wrapper_with_handler(handler)
    for _ in range(registry.BREAKER_THRESHOLD):
        assert post(client).json()["error_code"] == "REGISTRY_TIMEOUT"
    assert post(client).json()["error_code"] == "REGISTRY_DOWN"


def test_throttles_and_business_failures_do_not_open_the_breaker(wrapper_with_handler):
    answers = [httpx.Response(429, json={"state": "FAILED", "code": "E388"}, headers={"Retry-After": "1"}),
               httpx.Response(200, json={"state": "FAILED", "code": "E214"})]
    state = {"i": 0}

    def handler(req):
        state["i"] += 1
        return answers[state["i"] % 2]

    client, _ = wrapper_with_handler(handler)
    for _ in range(registry.BREAKER_THRESHOLD * 3):
        assert post(client).json()["error_code"] in ("REGISTRY_THROTTLED", "REGISTRY_FAILURE")


def test_replays_are_served_even_while_the_breaker_is_open(wrapper_with_handler, monkeypatch):
    FakeClock(monkeypatch)
    healthy = [True]

    def handler(req):
        return httpx.Response(200, json=FOUND) if healthy[0] else httpx.Response(503, text="down")

    client, _ = wrapper_with_handler(handler)
    post(client, "keep")
    healthy[0] = False
    for _ in range(registry.BREAKER_THRESHOLD):
        post(client, None)
    assert post(client, None).json()["error_code"] == "REGISTRY_DOWN"
    assert_envelope(post(client, "keep"), http_status=200, error_code=None, billed=False, replayed=True)


def test_slow_provider_mock_returns_504_quickly_in_a_real_server(monkeypatch):
    """End to end with a REAL socket and the real httpx timeout (TestClient ignores timeouts): the mock stalls
    for MOCK_STALL_SECONDS in slow mode, the wrapper must answer 504 after ~3.5s, not wait out the stall."""
    import socket
    import uvicorn
    import importlib
    from provider import mock_provider

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    port = free_port()
    mock_provider.reset_state()
    monkeypatch.setattr(mock_provider, "STALL_SECONDS", 5.0)    # the shipped 14s stall would only slow the teardown
    server = uvicorn.Server(uvicorn.Config(mock_provider.app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        from fastapi.testclient import TestClient
        wrapper_app = importlib.reload(importlib.import_module("wrapper.app"))
        wrapper_app.http = httpx.Client()
        wrapper_app.PROVIDER_URL = f"http://127.0.0.1:{port}"
        httpx.post(f"http://127.0.0.1:{port}/_mode/slow")
        started = time.monotonic()
        r = TestClient(wrapper_app.app, raise_server_exceptions=False).post(
            "/v1/validate", json={"registration_number": PC}, headers=HDR)
        elapsed = time.monotonic() - started
        assert_envelope(r, http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
        assert 3.0 <= elapsed < 5.0, elapsed
    finally:
        server.should_exit = True
        thread.join(5)
