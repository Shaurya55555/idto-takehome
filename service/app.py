"""Registry check service v3: POST /screen, one charge per delivered answer.

Patched for ticket #5823 (see docs/RCA.md). The /screen response shape, the DD/MM/YYYY date and the
/charge-log list shape are unchanged. The lookup logic lives in common/registry.py and is shared with
the new wrapper (wrapper/app.py) so the two cannot drift apart again.
"""

import logging
import os
import threading
from datetime import datetime

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.concurrency import run_in_threadpool

from common import registry
from common.envelope import envelope
from common.errors import install_error_handlers

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = 6.00

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")
logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx logs every outbound call at INFO; we log our own summary line

app = FastAPI(title="Registry check service v3")
install_error_handlers(app)
http = httpx.Client(timeout=registry.ATTEMPT_TIMEOUT)   # was 45s: one stalled call held a worker for 45s
LEDGER: list[dict] = []
_ledger_lock = threading.Lock()


def book_charge(org_id: str, submission_id: str | None) -> None:
    with _ledger_lock:
        LEDGER.append({"org_id": org_id, "submission_id": submission_id, "amount": PRICE_PER_CHECK})
    log.info("charge_booked org=%s submission_id=%s amount=%.2f", org_id, submission_id, PRICE_PER_CHECK)


def reset_state() -> None:
    """Drop the submission cache and breaker for the current upstream client (used by tests)."""
    up = registry.upstream_for(http)
    up.store.clear()
    up.breaker.reset()


def _to_screen_shape(reg: str):
    def shape(entity: dict) -> dict:
        return {"registration_number": reg, "entity_name": entity["entity_name"],
                "incorporated_on": datetime.strptime(entity["incorporated_on"], "%Y-%m-%d").strftime("%d/%m/%Y"),
                "entity_status": entity["entity_status"]}
    return shape


def _screen(raw: bytes, org_id: str | None, submission_id: str | None):
    org_id = (org_id or "").strip()
    if not org_id:
        return envelope("MALFORMED_REQUEST", "X-Org-Id header is required.", billed=False)
    submission_id = (submission_id or "").strip() or None
    try:
        body, reg = registry.parse_json_body(raw, ("director_name",))   # trim + uppercase exactly once, here
    except registry.BadRequest as exc:
        return envelope("MALFORMED_REQUEST", str(exc), billed=False)
    outcome = registry.process(http=http, base_url=PROVIDER_URL, org=org_id, submission_id=submission_id,
                               body=body, reg=reg, shape=_to_screen_shape(reg),
                               charge=lambda _code: book_charge(org_id, submission_id))
    return registry.respond(outcome)


@app.post("/screen")
async def check(request: Request):
    raw = await request.body()
    return await run_in_threadpool(_screen, raw, request.headers.get("x-org-id"), request.headers.get("x-submission-id"))


@app.get("/charge-log")
def charges(x_org_id: str = Header(...)):
    with _ledger_lock:
        return [row for row in LEDGER if row["org_id"] == x_org_id]
