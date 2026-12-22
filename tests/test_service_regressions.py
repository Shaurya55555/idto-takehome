"""One regression test per root cause of ticket #5823 (see docs/RCA.md). Each asserts on behaviour
(status, billed, charges, logs) and FAILS on service/app_original.py, PASSES on service/app.py.

    SERVICE_IMPL=service.app_original pytest tests/test_service_regressions.py   # before: red
    pytest tests/test_service_regressions.py                                      # after: green
"""

import logging

import httpx
import pytest

from tests.helpers import assert_envelope

ORG = {"X-Org-Id": "org_sorrel"}
PC = "27BRKN2014PC481"          # normal record, PascalCase keys, DD/MM/YYYY
LLP = "33DNBR2017LL219"         # LLP record: provider now sends snake_case keys + ISO date (RC1)
E214 = "24VRDL2019PC777"        # provider answers FAILED/E214 for this number (RC2)
DIRECTOR = "TANVI MARKANDE"


def hdr(sub=None, org="org_sorrel"):
    h = {"X-Org-Id": org}
    if sub:
        h["X-Submission-Id"] = sub
    return h


def charges(service, org="org_sorrel"):
    return service.get("/charge-log", headers={"X-Org-Id": org}).json()


# RC1: LLP records use a different payload shape -> KeyError -> HTTP 500, and the customer was still charged.
def test_rc1_llp_record_is_served_with_unchanged_response_shape(service):
    r = service.post("/screen", json={"registration_number": LLP, "director_name": DIRECTOR}, headers=hdr("SRL-7430"))
    body = assert_envelope(r, http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number": LLP, "entity_name": "QUORVIN TEXTILES LLP",
                            "incorporated_on": "17/03/2017", "entity_status": "LIVE"}
    assert len(charges(service)) == 1


# RC2: the charge was booked in a `finally`, so provider failures were billed to the customer.
def test_rc2_provider_failure_is_not_charged(service):
    r = service.post("/screen", json={"registration_number": E214}, headers=hdr("SRL-7332"))
    assert_envelope(r, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert charges(service) == []


# RC3: no idempotency. The customer's client retries 5x with the same submission id: we charged 5x.
def test_rc3_retries_with_same_submission_id_are_charged_once(service, provider):
    replies = [service.post("/screen", json={"registration_number": PC}, headers=hdr("SRL-7421")) for _ in range(5)]
    assert_envelope(replies[0], http_status=200, error_code=None, billed=True)
    for r in replies[1:]:
        body = assert_envelope(r, http_status=200, error_code=None, billed=False, replayed=True)
        assert body["data"] == replies[0].json()["data"]
    assert len(charges(service)) == 1
    assert provider.get("/_usage").json()["billable_calls"] == 1   # and the provider billed us once, not 5x


def test_rc3_same_submission_id_different_body_conflicts(service):
    service.post("/screen", json={"registration_number": PC}, headers=hdr("SRL-1"))
    r = service.post("/screen", json={"registration_number": "29QLMR2017LL236"}, headers=hdr("SRL-1"))
    assert_envelope(r, http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)
    assert len(charges(service)) == 1


def test_rc3_submission_ids_are_scoped_per_org(service):
    a = service.post("/screen", json={"registration_number": PC}, headers=hdr("S-1", "org_a"))
    b = service.post("/screen", json={"registration_number": PC}, headers=hdr("S-1", "org_b"))
    assert_envelope(a, http_status=200, error_code=None, billed=True)
    assert_envelope(b, http_status=200, error_code=None, billed=True)


# RC4: no resilience. A transient provider 503 became a customer-facing failure for the whole batch item.
def test_rc4_transient_provider_error_is_retried_inside_the_service(service_with_handler):
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.headers.get("x-call-id"))
        if len(calls) == 1:
            return httpx.Response(503, text="<html>Service Unavailable</html>")
        return httpx.Response(200, json={"state": "DONE", "ref": "HCD-PC481", "entity": {
            "EntityName": "QUORVIN TEXTILES PRIVATE LIMITED", "IncorpDate": "17/03/2014", "EntityStatus": "LIVE"}})

    service = service_with_handler(handler)
    r = service.post("/screen", json={"registration_number": PC}, headers=hdr("SRL-7442"))
    assert_envelope(r, http_status=200, error_code=None, billed=True)
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0], "retry must reuse the same dedupe key"
    assert len(charges(service)) == 1


def test_rc4_provider_outage_is_never_charged(service, provider):
    provider.post("/_mode/outage")
    r = service.post("/screen", json={"registration_number": PC}, headers=hdr("SRL-7442"))
    assert_envelope(r, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert charges(service) == []
    assert "Service Unavailable" not in r.text and "<html" not in r.text


# RC5: PII in logs: full registration numbers, director names and the provider's raw body.
def test_rc5_logs_contain_no_registration_number_director_or_raw_body(service, caplog):
    with caplog.at_level(logging.DEBUG):
        service.post("/screen", json={"registration_number": PC, "director_name": DIRECTOR}, headers=hdr("SRL-7421"))
        service.post("/screen", json={"registration_number": LLP, "director_name": DIRECTOR}, headers=hdr("SRL-7430"))
        service.post("/screen", json={"registration_number": E214, "director_name": DIRECTOR}, headers=hdr("SRL-7332"))
    text = caplog.text
    assert text, "expected the service to log something"
    for secret in (PC, LLP, E214, DIRECTOR, "QUORVIN TEXTILES", "HaldenCorporateData", "IncorpDate", "incorp_date"):
        assert secret not in text, f"{secret!r} leaked into logs"


# Contract: input check, envelope for every error, normalisation (shared Part 1 rules apply to /screen).
@pytest.mark.parametrize("payload", [{}, {"registration_number": "NOPE"}, {"registration_number": 5},
                                     {"registration_number": "27BRKN2014PC48"}])
def test_bad_registration_number_is_400_envelope_and_free(service, provider, payload):
    r = service.post("/screen", json=payload, headers=hdr("S-bad"))
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_missing_org_header_and_non_json_body_are_400_envelope(service):
    r = service.post("/screen", json={"registration_number": PC})
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    r = service.post("/screen", content=b"not json", headers=ORG)
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_registration_number_is_trimmed_uppercased_once_and_echoed(service):
    r = service.post("/screen", json={"registration_number": "  27brkn2014pc481 "}, headers=hdr("S-n"))
    assert r.json()["data"]["registration_number"] == PC
    again = service.post("/screen", json={"registration_number": PC}, headers=hdr("S-n"))
    assert again.json()["replayed"] is True       # compared after trim + uppercase


def test_invalid_request_with_known_submission_id_gets_400_not_replay(service):
    service.post("/screen", json={"registration_number": PC}, headers=hdr("S-k"))
    r = service.post("/screen", json={"registration_number": "bad"}, headers=hdr("S-k"))
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_no_match_is_charged_once_and_replays(service):
    nm = "33OKHL2014PC310"
    first = service.post("/screen", json={"registration_number": nm}, headers=hdr("S-nm"))
    assert_envelope(first, http_status=200, error_code="NO_MATCH", billed=True)
    again = service.post("/screen", json={"registration_number": nm}, headers=hdr("S-nm"))
    assert_envelope(again, http_status=200, error_code="NO_MATCH", billed=False, replayed=True)
    assert len(charges(service)) == 1


def test_error_then_retry_is_a_fresh_attempt_that_can_succeed(service_with_handler):
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        if state["n"] <= 3:           # all 3 attempts of the first request fail
            return httpx.Response(503, text="down")
        return httpx.Response(200, json={"state": "DONE", "entity": {
            "EntityName": "X LTD", "IncorpDate": "01/02/2010", "EntityStatus": "LIVE"}})

    service = service_with_handler(handler)
    first = service.post("/screen", json={"registration_number": PC}, headers=hdr("S-r"))
    assert_envelope(first, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    second = service.post("/screen", json={"registration_number": PC}, headers=hdr("S-r"))
    assert_envelope(second, http_status=200, error_code=None, billed=True)
    assert len(charges(service)) == 1
