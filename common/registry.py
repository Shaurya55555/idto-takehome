"""Shared registry-lookup core.

Used by BOTH the new wrapper (POST /v1/validate) and the patched legacy service (POST /screen), so the
billing, idempotency, retry and logging rules exist exactly once and cannot drift apart again.

Pieces:
  * input helpers          normalise / mask / parse_json_body
  * normalise_entity       tolerates both provider payload shapes (the root cause of the ticket)
  * call_provider          timeouts, total budget, safe retries, dedupe key, circuit breaker
  * SubmissionStore        (org, submission id) idempotency: replay, conflict, wait on in-flight
  * process                glue: store -> provider -> charge, one place decides `billed`
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable

import httpx

from common.envelope import envelope

log = logging.getLogger("regcheck")

# ---- tunables (Part 4) -------------------------------------------------------------------------------
ATTEMPT_TIMEOUT = 3.5            # give up on one provider attempt after this many seconds
TOTAL_BUDGET = 11.0              # ...and on the whole request after this many
MAX_ATTEMPTS = 3                 # 1 try + 2 retries, only for failures that cannot have been billed
BACKOFF = (0.25, 0.5)            # sleep before retry 1 / retry 2
BREAKER_THRESHOLD = 3            # consecutive failed requests before the breaker opens
BREAKER_COOLDOWN = 15.0          # seconds the breaker stays open before one probe is allowed

REG_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$")

# Indirection so tests can drive time without sleeping (monkeypatch registry.monotonic / registry.sleep).
monotonic = time.monotonic
sleep = time.sleep


# ---- input helpers -----------------------------------------------------------------------------------
class BadRequest(Exception):
    """Request failed our own validation. Message is safe to return to the customer."""


def normalise_reg(value: str) -> str:
    return value.strip().upper()


def mask_reg(reg: str) -> str:
    """First 2 and last 3 characters stay, everything between becomes '*' (10 of them for a valid number)."""
    return reg[:2] + "*" * max(len(reg) - 5, 0) + reg[-3:] if len(reg) > 5 else "*" * len(reg)


def parse_json_body(raw: bytes, optional_text_fields: tuple[str, ...]) -> tuple[dict, str]:
    """Return (body, normalised registration number) or raise BadRequest. Runs before any provider call."""
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise BadRequest("Request body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise BadRequest("Request body must be a JSON object.")
    reg = body.get("registration_number")
    if not isinstance(reg, str):
        raise BadRequest("registration_number is required and must be a string.")
    for name in optional_text_fields:
        if body.get(name) is not None and not isinstance(body[name], str):
            raise BadRequest(f"{name} must be a string when present.")
    reg = normalise_reg(reg)
    if not REG_PATTERN.match(reg):
        raise BadRequest("registration_number must be 15 characters: 2 digits, 4 letters, 4 digits, 2 letters, 3 digits.")
    return body, reg


def fingerprint(body: dict, reg: str) -> str:
    """Identity of a request for idempotency: normalised registration number, every other field exact."""
    return json.dumps({**body, "registration_number": reg}, sort_keys=True, separators=(",", ":"))


# ---- provider payload normalisation ------------------------------------------------------------------
_KEY_ALIASES = {"entityname": "entity_name", "incorpdate": "incorporated_on", "incorporationdate": "incorporated_on",
                "incorporatedon": "incorporated_on", "entitystatus": "entity_status"}


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):       # PascalCase records use DD/MM/YYYY, LLP records use ISO
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def normalise_entity(raw: Any) -> dict | None:
    """Map either provider shape to {entity_name, incorporated_on (ISO), entity_status}; None if unusable.

    The provider sends {"EntityName","IncorpDate" DD/MM/YYYY,"EntityStatus"} for most records but
    {"entity_name","incorp_date" YYYY-MM-DD,"entity_status"} for LLPs. Keys are compared case- and
    underscore-insensitively so the next cosmetic change does not take us down again.
    """
    if not isinstance(raw, dict):
        return None
    found: dict[str, Any] = {}
    for key, value in raw.items():
        canon = re.sub(r"[^a-z]", "", str(key).lower())
        if canon in _KEY_ALIASES:
            found[_KEY_ALIASES[canon]] = value
    d = _parse_date(found.get("incorporated_on"))
    name, status = found.get("entity_name"), found.get("entity_status")
    if d is None or not isinstance(name, str) or not name.strip() or not isinstance(status, str) or not status.strip():
        return None
    return {"entity_name": name.strip(), "incorporated_on": d.isoformat(), "entity_status": status.strip()}


# ---- circuit breaker ---------------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> (THRESHOLD consecutive failed requests) -> open -> (COOLDOWN) -> half-open (one probe) -> closed/open."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self.failures = 0
        self.opened_at: float | None = None
        self.probing = False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if monotonic() - self.opened_at >= BREAKER_COOLDOWN else "open"

    def retry_after(self) -> int:
        if self.opened_at is None:
            return 0
        return max(1, int(BREAKER_COOLDOWN - (monotonic() - self.opened_at) + 0.999))

    def allow(self) -> bool:
        with self._lock:
            if self.opened_at is None:
                return True
            if monotonic() - self.opened_at >= BREAKER_COOLDOWN and not self.probing:
                self.probing = True          # exactly one probe request goes through
                return True
            return False

    def record(self, ok: bool) -> None:
        with self._lock:
            self.probing = False
            if ok:
                self.failures, self.opened_at = 0, None
                return
            self.failures += 1
            if self.opened_at is not None or self.failures >= BREAKER_THRESHOLD:
                self.opened_at = monotonic()


# ---- calling the provider ----------------------------------------------------------------------------
@dataclass
class Lookup:
    error_code: str | None                  # None = found; otherwise the envelope error code
    entity: dict | None = None              # normalised entity when found
    retry_after: int | None = None
    attempts: int = 0
    reason: str = ""                        # short, PII-free, for logs only


_NO_RETRY_FAILURE = Lookup("REGISTRY_FAILURE", reason="unusable_response")


def _classify(resp: httpx.Response) -> tuple[Lookup | None, bool, bool]:
    """-> (final Lookup or None if retryable, provider_healthy, retryable)."""
    if resp.status_code == 429:
        return Lookup("REGISTRY_THROTTLED", retry_after=_retry_after(resp), reason="http_429"), True, False
    if resp.status_code >= 500:
        return None, False, True
    if resp.status_code != 200:
        return Lookup("REGISTRY_FAILURE", reason=f"http_{resp.status_code}"), True, False
    try:
        body = resp.json()
    except ValueError:
        return None, False, True            # truncated JSON: same dedupe key on retry, so no second bill
    if not isinstance(body, dict):
        return Lookup("REGISTRY_FAILURE", reason="unusable_response"), True, False
    state = body.get("state")
    if state == "DONE":
        if body.get("entity") is None:
            return Lookup(("NO_MATCH")), True, False
        entity = normalise_entity(body["entity"])
        if entity is None:
            return Lookup("REGISTRY_FAILURE", reason="unrecognised_entity_shape"), True, False
        return Lookup(None, entity=entity), True, False
    if state == "FAILED":
        code = body.get("code")
        if code == "E117":
            return Lookup("MALFORMED_REQUEST", reason="provider_rejected_number"), True, False
        if code == "E388":
            return Lookup("REGISTRY_THROTTLED", retry_after=_retry_after(resp), reason="provider_E388"), True, False
        return Lookup("REGISTRY_FAILURE", reason=f"provider_{code}"), True, False   # e.g. E214: deterministic, never retry
    return Lookup("REGISTRY_FAILURE", reason="unknown_state"), True, False


def _retry_after(resp: httpx.Response) -> int | None:
    try:
        return max(1, int(float(resp.headers.get("retry-after", ""))))
    except ValueError:
        return None


def call_provider(http: httpx.Client, base_url: str, reg: str, breaker: CircuitBreaker) -> Lookup:
    """One logical lookup. Retries ONLY failures the provider cannot have billed (5xx, connect errors, truncated
    200 under the same dedupe key). Never retries a timeout (the provider may have billed it and, per its docs,
    does not remember the key), a throttle (billed, and pointless before Retry-After), or a deterministic FAILED."""
    if not breaker.allow():
        return Lookup("REGISTRY_DOWN", retry_after=breaker.retry_after(), reason="breaker_open")
    call_id = "idto-" + uuid.uuid4().hex     # one per logical lookup; every retry of THIS lookup reuses it
    deadline = monotonic() + TOTAL_BUDGET
    attempt, last = 0, Lookup("REGISTRY_FAILURE", reason="no_attempt")
    while attempt < MAX_ATTEMPTS:
        remaining = deadline - monotonic()
        if remaining <= 0:
            breaker.record(False)
            return Lookup("REGISTRY_TIMEOUT", attempts=attempt, reason="budget_exhausted")
        attempt += 1
        try:
            resp = http.post(f"{base_url}/api/v3/entity/fetch", json={"brn": reg}, headers={"X-Call-Id": call_id},
                             timeout=min(ATTEMPT_TIMEOUT, remaining))
        except httpx.TimeoutException:
            breaker.record(False)
            return Lookup("REGISTRY_TIMEOUT", attempts=attempt, reason="attempt_timeout")
        except httpx.TransportError as exc:
            last, healthy, retryable = Lookup("REGISTRY_FAILURE", reason=type(exc).__name__), False, True
        else:
            result, healthy, retryable = _classify(resp)
            last = result or Lookup("REGISTRY_FAILURE", reason=f"http_{resp.status_code}" if resp.status_code != 200 else "unparseable_200")
        last.attempts = attempt
        if not retryable:
            breaker.record(healthy)
            return last
        if attempt >= MAX_ATTEMPTS or deadline - monotonic() <= BACKOFF[attempt - 1] + 0.05:
            break
        sleep(BACKOFF[attempt - 1])
    breaker.record(False)
    return last


# ---- idempotency -------------------------------------------------------------------------------------
@dataclass
class Entry:
    fp: str
    event: threading.Event = field(default_factory=threading.Event)
    result: dict | None = None              # original success body (error_code, message, data); None until done / on error


class SubmissionStore:
    """Keyed by (org id, submission id). Remembers successes only; errors are not remembered."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], Entry] = {}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def begin(self, key: tuple[str, str], fp: str) -> tuple[str, Entry]:
        """-> ('run', entry) caller must finish it | ('replay', entry) | ('conflict', entry)."""
        while True:
            with self._lock:
                entry = self._entries.get(key)
                if entry is None:
                    entry = self._entries[key] = Entry(fp)
                    return "run", entry
                if entry.fp != fp:
                    return "conflict", entry
                if entry.result is not None:
                    return "replay", entry
                waiter = entry                   # same body, first request still in flight: wait for it
            waiter.event.wait(timeout=TOTAL_BUDGET + 2)
            with self._lock:
                if waiter.result is not None:
                    return "replay", waiter
                if self._entries.get(key) is waiter:
                    # still running after our wait budget; do not run a second lookup beside it
                    continue
            # first attempt errored and was forgotten: loop and make a fresh attempt (maybe as the new owner)

    def finish(self, key: tuple[str, str], entry: Entry, result: dict | None) -> None:
        with self._lock:
            if result is None:
                if self._entries.get(key) is entry:
                    del self._entries[key]       # errors are not remembered
            else:
                entry.result = result
        entry.event.set()


class Upstream:
    """State scoped to one provider client: submission cache + circuit breaker. Swapping the client (config
    change, test) therefore starts clean, and no extra state has to be reset by hand."""

    def __init__(self) -> None:
        self.store = SubmissionStore()
        self.breaker = CircuitBreaker()


_upstreams: "weakref.WeakKeyDictionary[httpx.Client, Upstream]" = weakref.WeakKeyDictionary()
_upstreams_lock = threading.Lock()


def upstream_for(http: httpx.Client) -> Upstream:
    with _upstreams_lock:
        if http not in _upstreams:
            _upstreams[http] = Upstream()
        return _upstreams[http]


# ---- orchestration -----------------------------------------------------------------------------------
MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "The registration number was rejected.",
    "SUBMISSION_CONFLICT": "This X-Submission-Id was already used with a different request body.",
    "REGISTRY_THROTTLED": "The registry is rate limiting us. Retry after the indicated delay.",
    "REGISTRY_FAILURE": "The registry lookup could not be completed. You were not charged.",
    "REGISTRY_TIMEOUT": "The registry did not answer in time. You were not charged.",
    "REGISTRY_DOWN": "The registry is temporarily unavailable. You were not charged; retry shortly.",
}


@dataclass
class Outcome:
    error_code: str | None
    message: str
    data: dict | None
    billed: bool
    replayed: bool = False
    retry_after: int | None = None

    @property
    def success(self) -> bool:
        return self.error_code in (None, "NO_MATCH")


def process(*, http: httpx.Client, base_url: str, org: str, submission_id: str | None, body: dict, reg: str,
            shape: Callable[[dict], dict], charge: Callable[[str | None], None]) -> Outcome:
    """Run one validated request end to end. `shape` builds the app-specific `data`, `charge` books the money.
    The ONLY place that decides billed=True is the success branch below, after the answer is in hand."""
    up = upstream_for(http)
    started = monotonic()
    key = (org, submission_id) if submission_id else None
    entry = None
    if key:
        verdict, entry = up.store.begin(key, fingerprint(body, reg))
        if verdict == "conflict":
            log.info("validation org=%s sub=%s outcome=SUBMISSION_CONFLICT billed=False", org, submission_id)
            return Outcome("SUBMISSION_CONFLICT", MESSAGES["SUBMISSION_CONFLICT"], None, False)
        if verdict == "replay":
            r = entry.result
            log.info("validation org=%s sub=%s reg=%s outcome=%s replayed=True billed=False",
                     org, submission_id, mask_reg(reg), r["error_code"])
            return Outcome(r["error_code"], r["message"], r["data"], False, replayed=True)
    result = None
    try:
        lookup = call_provider(http, base_url, reg, up.breaker)
        if lookup.error_code in (None, "NO_MATCH"):
            data = shape(lookup.entity) if lookup.error_code is None else None
            outcome = Outcome(lookup.error_code, MESSAGES[lookup.error_code], data, True)
            charge(lookup.error_code)
            result = {"error_code": outcome.error_code, "message": outcome.message, "data": outcome.data}
        else:
            outcome = Outcome(lookup.error_code, MESSAGES[lookup.error_code], None, False, retry_after=lookup.retry_after)
        log.info("validation org=%s sub=%s reg=%s outcome=%s billed=%s attempts=%d reason=%s ms=%d",
                 org, submission_id, mask_reg(reg), outcome.error_code, outcome.billed, lookup.attempts,
                 lookup.reason or "-", (monotonic() - started) * 1000)
        return outcome
    finally:
        if key:
            up.store.finish(key, entry, result)


def respond(outcome: Outcome):
    """Outcome -> envelope response (adds Retry-After for throttle / breaker so well-behaved clients can back off)."""
    headers = {"Retry-After": str(outcome.retry_after)} if outcome.retry_after else None
    return envelope(outcome.error_code, outcome.message, outcome.data, billed=outcome.billed,
                    replayed=outcome.replayed, headers=headers)
