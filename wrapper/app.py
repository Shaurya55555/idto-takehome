"""Standard API v1: POST /v1/validate (company registration check) and GET /v1/billing.

Start: PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001

All provider knowledge lives in common/registry.py (shared with the patched legacy /screen service):
payload normalisation, timeouts, safe retries, dedupe key, circuit breaker, idempotency. This file only
owns the v1 contract: headers, request check, response shape, billing records.
"""

import logging
import os
import threading
from decimal import Decimal

import httpx
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from common import registry
from common.envelope import envelope
from common.errors import install_error_handlers

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE = Decimal("6.00")
CURRENCY = "INR"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")
logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx logs every outbound call at INFO; we log our own summary line

app = FastAPI(title="Registry validation API v1")
install_error_handlers(app)
http = httpx.Client(timeout=registry.ATTEMPT_TIMEOUT)   # sync client; every provider call goes through it

_charges: list[dict] = []
_charges_lock = threading.Lock()


def _record_charge(org_id: str, submission_id: str | None, error_code: str | None) -> None:
    with _charges_lock:
        _charges.append({"org_id": org_id, "submission_id": submission_id, "error_code": error_code, "amount": PRICE})
    log.info("charge_booked org=%s sub=%s error_code=%s amount=%s", org_id, submission_id, error_code, PRICE)


def _shape(reg: str):
    def shape(entity: dict) -> dict:
        return {"registration_number_masked": registry.mask_reg(reg), "entity_name": entity["entity_name"],
                "incorporated_on": entity["incorporated_on"], "entity_status": entity["entity_status"]}
    return shape


def _validate(raw: bytes, org_id: str | None, submission_id: str | None):
    # Request validation first (header, body, input check): it beats any submission-id lookup.
    org_id = (org_id or "").strip()
    if not org_id:
        return envelope("MALFORMED_REQUEST", "X-Org-Id header is required.", billed=False)
    submission_id = (submission_id or "").strip() or None
    try:
        body, reg = registry.parse_json_body(raw, ("purpose",))
    except registry.BadRequest as exc:
        return envelope("MALFORMED_REQUEST", str(exc), billed=False)
    # `purpose` stays in `body` only so it takes part in the replay comparison. It is never sent upstream,
    # never logged and never returned.
    outcome = registry.process(http=http, base_url=PROVIDER_URL, org=org_id, submission_id=submission_id,
                               body=body, reg=reg, shape=_shape(reg),
                               charge=lambda code: _record_charge(org_id, submission_id, code))
    return registry.respond(outcome)


@app.post("/v1/validate")
async def validate(request: Request):
    raw = await request.body()
    return await run_in_threadpool(_validate, raw, request.headers.get("x-org-id"), request.headers.get("x-submission-id"))


@app.get("/v1/billing")
async def billing(request: Request):
    org_id = (request.headers.get("x-org-id") or "").strip()
    if not org_id:
        return envelope("MALFORMED_REQUEST", "X-Org-Id header is required.", billed=False)
    with _charges_lock:
        rows = [c for c in _charges if c["org_id"] == org_id]
    total = sum((c["amount"] for c in rows), Decimal("0.00"))
    # Billing is an internal read: plain JSON, not the envelope. Money is a string with two decimals.
    return {"org_id": org_id, "currency": CURRENCY, "total": f"{total:.2f}",
            "charges": [{"submission_id": c["submission_id"], "error_code": c["error_code"],
                         "amount": f"{c['amount']:.2f}"} for c in rows]}
