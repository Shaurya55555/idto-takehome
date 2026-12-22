"""Part 1: every row of the outcome table, billing, submission ids, logging. Through the API, against the mock in-process."""

import logging

from tests.helpers import assert_envelope

PC = "27BRKN2014PC481"
LLP = "33DNBR2017LL219"
NO_MATCH = "33OKHL2014PC310"
E214 = "24VRDL2019PC777"


def h(sub=None, org="org_demo"):
    out = {"X-Org-Id": org}
    if sub:
        out["X-Submission-Id"] = sub
    return out


def validate(client, reg=PC, sub=None, org="org_demo", **extra):
    return client.post("/v1/validate", json={"registration_number": reg, **extra}, headers=h(sub, org))


# ---- outcome table -----------------------------------------------------------------------------------
def test_found_company_pascal_case_record(wrapper):
    body = assert_envelope(validate(wrapper), http_status=200, error_code=None, billed=True)
    assert body["status"] == "success" and body["message"]
    assert body["data"] == {"registration_number_masked": "27**********481",
                            "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
                            "incorporated_on": "2014-03-17", "entity_status": "LIVE"}


def test_found_company_llp_record_uses_the_other_provider_shape(wrapper):
    body = assert_envelope(validate(wrapper, LLP), http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number_masked": "33**********219",
                            "entity_name": "QUORVIN TEXTILES LLP", "incorporated_on": "2017-03-17", "entity_status": "LIVE"}


def test_struck_off_entity_status_is_passed_through(wrapper):
    body = validate(wrapper, "27BRKN2014PC555").json()
    assert body["data"]["entity_status"] == "STRUCK_OFF"


def test_no_match_is_200_and_billed(wrapper):
    body = assert_envelope(validate(wrapper, NO_MATCH), http_status=200, error_code="NO_MATCH", billed=True)
    assert body["data"] is None and body["status"] == "success"


def test_malformed_input_is_400_and_never_reaches_the_provider(wrapper, provider):
    for reg in ("", "NOPE", "27BRKN2014PC48", "27BRKN2014PC4811", "AABRKN2014PC481", "27BRKN20X4PC481", "27 BRKN2014PC481"):
        assert_envelope(validate(wrapper, reg, "S"), http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_missing_org_header_body_missing_not_json_wrong_types_are_400_envelopes(wrapper):
    assert_envelope(wrapper.post("/v1/validate", json={"registration_number": PC}),
                    http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    for kwargs in ({}, {"content": b""}, {"content": b"{not json"}, {"json": ["a"]}, {"json": "x"}, {"json": None},
                   {"json": {"registration_number": None}}, {"json": {"registration_number": 27}},
                   {"json": {"registration_number": PC, "purpose": 5}}):
        r = wrapper.post("/v1/validate", headers={"X-Org-Id": "o"}, **kwargs)
        assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert wrapper.get("/v1/billing").json()["error_code"] == "MALFORMED_REQUEST"


def test_blank_org_header_is_malformed(wrapper):
    r = wrapper.post("/v1/validate", json={"registration_number": PC}, headers={"X-Org-Id": "   "})
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_provider_rejecting_the_number_is_400_not_billed(wrapper, provider):
    # well formed for us (passes the regex) but the provider rejects state code 00 with E117
    r = validate(wrapper, "00BRKN2014PC481")
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_provider_failure_e214_is_502_and_free(wrapper):
    assert_envelope(validate(wrapper, E214), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert wrapper.get("/v1/billing", headers=h()).json()["charges"] == []


def test_provider_throttle_is_429_free_and_carries_retry_after(wrapper, provider):
    provider.post("/_mode/ratelimit")
    r = validate(wrapper)
    assert_envelope(r, http_status=429, error_code="REGISTRY_THROTTLED", billed=False)
    assert r.headers["retry-after"] == "3"
    assert provider.get("/_usage").json()["billable_calls"] == 1   # exactly one throttled call: no retry burned quota


def test_provider_outage_html_is_502_without_leaking_html(wrapper, provider):
    provider.post("/_mode/outage")
    r = validate(wrapper)
    assert_envelope(r, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert "<html" not in r.text.lower() and "Service Unavailable" not in r.text


def test_provider_truncated_json_is_502_and_costs_us_one_lookup_not_three(wrapper, provider):
    provider.post("/_mode/malformed")
    assert_envelope(validate(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 1   # retries reuse X-Call-Id so the provider bills once


def test_unrecognised_entity_shape_is_502_not_a_crash(wrapper_with_handler):
    import httpx
    client, _ = wrapper_with_handler(lambda req: httpx.Response(200, json={"state": "DONE", "entity": {"surprise": 1}}))
    assert_envelope(validate(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)


def test_every_error_is_inside_the_envelope(wrapper):
    for r in (wrapper.get("/nope"), wrapper.put("/v1/validate"), wrapper.get("/v1/validate"),
              wrapper.post("/v1/validate", content=b"\xff\xfe", headers={"X-Org-Id": "o"})):
        assert set(r.json()) == {"status", "error_code", "message", "data", "billed"}, r.text
        assert r.json()["billed"] is False


# ---- billing -----------------------------------------------------------------------------------------
def test_billing_lists_charges_as_strings_with_two_decimals(wrapper):
    validate(wrapper, PC, "s-1")
    validate(wrapper, NO_MATCH)
    validate(wrapper, E214, "s-3")                    # failed: not charged
    r = wrapper.get("/v1/billing", headers=h())
    assert r.status_code == 200
    assert r.json() == {"org_id": "org_demo", "currency": "INR", "total": "12.00",
                        "charges": [{"submission_id": "s-1", "error_code": None, "amount": "6.00"},
                                    {"submission_id": None, "error_code": "NO_MATCH", "amount": "6.00"}]}


def test_billing_is_per_org_and_empty_is_zero(wrapper):
    validate(wrapper, PC, "x", org="org_a")
    assert wrapper.get("/v1/billing", headers=h(org="org_b")).json() == {
        "org_id": "org_b", "currency": "INR", "total": "0.00", "charges": []}
    assert wrapper.get("/v1/billing", headers=h(org="org_a")).json()["total"] == "6.00"


# ---- submission ids ----------------------------------------------------------------------------------
def test_replay_returns_original_body_unbilled_and_charges_once(wrapper, provider):
    first = validate(wrapper, PC, "SUB-1", purpose="vendor onboarding")
    again = validate(wrapper, PC, "SUB-1", purpose="vendor onboarding")
    assert_envelope(first, http_status=200, error_code=None, billed=True)
    body = assert_envelope(again, http_status=200, error_code=None, billed=False, replayed=True)
    assert body["data"] == first.json()["data"] and body["message"] == first.json()["message"]
    assert wrapper.get("/v1/billing", headers=h()).json()["total"] == "6.00"
    assert provider.get("/_usage").json()["billable_calls"] == 1


def test_no_match_replays_too(wrapper):
    validate(wrapper, NO_MATCH, "n-1")
    again = validate(wrapper, NO_MATCH, "n-1")
    assert_envelope(again, http_status=200, error_code="NO_MATCH", billed=False, replayed=True)


def test_replay_compares_registration_number_after_trim_and_uppercase(wrapper):
    validate(wrapper, PC, "s")
    again = validate(wrapper, "  27brkn2014pc481\t", "s")
    assert_envelope(again, http_status=200, error_code=None, billed=False, replayed=True)


def test_same_submission_id_with_other_registration_number_conflicts(wrapper):
    validate(wrapper, PC, "s")
    assert_envelope(validate(wrapper, LLP, "s"), http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)


def test_other_fields_compare_exactly_purpose_change_conflicts_and_case_matters(wrapper):
    validate(wrapper, PC, "s", purpose="vendor onboarding")
    for purpose in ("Vendor onboarding", "vendor onboarding ", "other"):
        assert_envelope(validate(wrapper, PC, "s", purpose=purpose), http_status=409,
                        error_code="SUBMISSION_CONFLICT", billed=False)
    assert_envelope(validate(wrapper, PC, "s"), http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)


def test_submission_ids_are_scoped_to_the_org(wrapper):
    a = validate(wrapper, PC, "same", org="org_a")
    b = validate(wrapper, LLP, "same", org="org_b")        # different body, different org: no conflict, no replay
    assert_envelope(a, http_status=200, error_code=None, billed=True)
    assert_envelope(b, http_status=200, error_code=None, billed=True)


def test_requests_without_submission_id_are_never_replayed(wrapper):
    validate(wrapper)
    assert_envelope(validate(wrapper), http_status=200, error_code=None, billed=True)
    assert wrapper.get("/v1/billing", headers=h()).json()["total"] == "12.00"


def test_errors_are_not_remembered(wrapper, provider):
    provider.post("/_mode/ratelimit")
    assert_envelope(validate(wrapper, PC, "s"), http_status=429, error_code="REGISTRY_THROTTLED", billed=False)
    provider.post("/_mode/normal")
    assert_envelope(validate(wrapper, PC, "s"), http_status=200, error_code=None, billed=True)   # fresh attempt, not a replay


def test_invalid_request_with_known_submission_id_gets_400_not_replay_or_conflict(wrapper):
    validate(wrapper, PC, "s")
    assert_envelope(validate(wrapper, "bad", "s"), http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    r = wrapper.post("/v1/validate", json={"registration_number": PC}, headers={"X-Submission-Id": "s"})   # no org
    assert_envelope(r, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_a_conflicting_request_does_not_poison_the_original_entry(wrapper):
    validate(wrapper, PC, "s")
    validate(wrapper, LLP, "s")
    assert_envelope(validate(wrapper, PC, "s"), http_status=200, error_code=None, billed=False, replayed=True)


# ---- privacy -----------------------------------------------------------------------------------------
def test_purpose_is_never_returned(wrapper):
    r = validate(wrapper, PC, "s", purpose="SECRET-PURPOSE-123")
    assert "SECRET-PURPOSE-123" not in r.text
    assert "SECRET-PURPOSE-123" not in validate(wrapper, PC, "s", purpose="SECRET-PURPOSE-123").text


def test_purpose_is_never_sent_to_the_provider(wrapper_with_handler):
    import httpx
    seen = []

    def handler(req):
        seen.append((req.read(), dict(req.headers)))
        return httpx.Response(200, json={"state": "DONE", "entity": None})

    client, _ = wrapper_with_handler(handler)
    validate(client, PC, "s", purpose="SECRET-PURPOSE-123")
    raw, headers = seen[0]
    assert raw == b'{"brn":"27BRKN2014PC481"}' or raw == b'{"brn": "27BRKN2014PC481"}'
    assert "SECRET-PURPOSE-123" not in str(headers) and "org_demo" not in str(headers) and PC not in str(headers)


def test_logs_never_contain_full_registration_number_purpose_or_provider_body(wrapper, provider, caplog):
    with caplog.at_level(logging.DEBUG):
        validate(wrapper, PC, "s", purpose="SECRET-PURPOSE-123")
        validate(wrapper, LLP, "s2")
        validate(wrapper, E214, "s3")
        provider.post("/_mode/malformed")
        validate(wrapper, "29QLMR2017LL236", "s4")
        provider.post("/_mode/outage")
        validate(wrapper, "29QLMR2017LL237", "s5")
    assert caplog.text
    for banned in (PC, LLP, E214, "29QLMR2017LL236", "29QLMR2017LL237", "SECRET-PURPOSE-123", "QUORVIN",
                   "HaldenCorporateData", "EntityName", "entity_name", "Please try again shortly", "TEST DIRECTOR"):
        assert banned not in caplog.text, banned
    assert "27**********481" in caplog.text           # masked form is fine and useful
