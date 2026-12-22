# Provider integration and a customer escalation

Take-home for the Full Stack Engineer (AI) role. One FastAPI wrapper over a flaky registry provider, an investigation of ticket #5823, and a patch for the live service.

**30-second version**

* **Ticket #5823 was not "down at night".** Four defects in our own service (an unhandled provider payload change for LLPs, charging for failed lookups, no idempotency, no outage handling) plus PII in logs. Sorrel's 18-business batch was charged **44** times (INR 264); the correct number was **9**. Reproduced exactly from the log, and fixed: `python scripts/replay_incident.py` shows 44 charges before and 15 after (the remaining 3 businesses cannot be served at all and are free). Details: [`docs/RCA.md`](docs/RCA.md).
* **The wrapper (`POST /v1/validate`, `GET /v1/billing`) never bills a customer or the provider twice**, even under retries, timeouts, throttling and truncated replies. A test runs every provider mode and reconciles *customer charges against provider usage*.
* 81 offline tests. Part 3 regression tests fail on the original code on behavioural assertions and pass on the fix (runs pasted below).

## Run it

Python 3.11+ (developed on 3.14).

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export PYTHONDONTWRITEBYTECODE=1

uvicorn provider.mock_provider:app --port 9000                            # terminal 1: mock provider
PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001    # terminal 2: new wrapper (Part 1/4)
PROVIDER_URL=http://127.0.0.1:9000 uvicorn service.app:app --port 8000    # terminal 3: patched legacy service (Part 3)

pytest                                                                     # everything, offline, ~80 s
pytest tests/test_service_regressions.py                                   # Part 3 regression tests, fixed code (green)
SERVICE_IMPL=service.app_original pytest tests/test_service_regressions.py # same tests, original code (red)
python scripts/analyze_log.py                                              # every number in the RCA, from the log
python scripts/replay_incident.py                                          # Friday's real batch, original vs patched
```

Try it:

```bash
curl -s localhost:8001/v1/validate -H 'Content-Type: application/json' -H 'X-Org-Id: org_demo' -H 'X-Submission-Id: s-1' \
  -d '{"registration_number": "27BRKN2014PC481", "purpose": "vendor onboarding"}'      # billed: true
# run it again: billed: false, replayed: true
curl -s localhost:8001/v1/billing -H 'X-Org-Id: org_demo'                              # total "6.00", one charge
curl -s -X POST localhost:9000/_mode/outage                                           # then validate: 502, free; 3 in a row, then 503 REGISTRY_DOWN
```

## What is where

| Path | Part | What |
|---|---|---|
| `wrapper/app.py` | 1 | v1 contract only: headers, input check, response shape, billing records |
| `common/registry.py` | 1, 3, 4 | The one shared core: payload normalisation, provider call (timeouts, budget, safe retries, dedupe key), circuit breaker, idempotency store, and `process()`, the only place that decides `billed` |
| `common/errors.py`, `common/envelope.py` | 1 | Every error through the envelope (extended with an optional `headers` argument for `Retry-After`) |
| `service/app.py` | 3 | Patched legacy `/screen`; response shape, `DD/MM/YYYY` and `/charge-log` unchanged. `service/app_original.py` is the untouched original |
| `tests/test_wrapper.py`, `test_reliability.py`, `test_service_regressions.py` | 1, 3, 4 | Contract, reliability, regression |
| `docs/RCA.md`, `CUSTOMER_REPLY.md`, `API.md`, `AI_USE.md`, `STUCK_LOG.md` | 2, 5, 6 | Documents. `docs/WALKTHROUGH.md` is a map of the code for the live call |
| `docs/evidence/` | 3 | Saved before/after test runs and the replay output |
| `scripts/` | 2, 3 | `analyze_log.py`, `replay_incident.py` |

The legacy service and the new wrapper share `common/registry.py` on purpose: this incident happened because billing, retry and parsing rules lived in one handler and drifted from what the provider actually does. There is now exactly one place to be wrong.

## Part 3: before and after (regression tests)

Same file, same tests, `SERVICE_IMPL` selects the code under test. All 15 failures are assertions on status, `billed`, charges, response body or log text, not import errors.

Before, on `service/app_original.py` (saved in `docs/evidence/before_fix.txt`):

```text
FAILED test_rc1_llp_record_is_served_with_unchanged_response_shape        (HTTP 500 instead of 200)
FAILED test_rc2_provider_failure_is_not_charged                           (billed:true and a charge on a 502)
FAILED test_rc3_retries_with_same_submission_id_are_charged_once          (5 charges, provider billed 5x)
FAILED test_rc3_same_submission_id_different_body_conflicts
FAILED test_rc4_transient_provider_error_is_retried_inside_the_service    (502, no retry)
FAILED test_rc5_logs_contain_no_registration_number_director_or_raw_body  (full number, director and raw body in logs)
FAILED test_bad_registration_number_is_400_envelope_and_free[payload0..3]
FAILED test_missing_org_header_and_non_json_body_are_400_envelope
FAILED test_registration_number_is_trimmed_uppercased_once_and_echoed
FAILED test_invalid_request_with_known_submission_id_gets_400_not_replay
FAILED test_no_match_is_charged_once_and_replays
FAILED test_error_then_retry_is_a_fresh_attempt_that_can_succeed
15 failed, 2 passed in 4.58s
```

After, on `service/app.py` (`docs/evidence/after_fix.txt`):

```text
.................                                                        [100%]
17 passed in 2.88s
```

Replay of the real Friday batch (`docs/evidence/replay_incident.txt`):

```text
ORIGINAL: customer charged 44 checks (INR 264) for 18 businesses | businesses answered:  9 | provider billed us for 39 lookups
PATCHED : customer charged 15 checks (INR  90) for 18 businesses | businesses answered: 15 | provider billed us for 15 lookups
```

## Design decisions and assumptions

**The money rule.** `billed` is decided in one place, after a usable answer is in hand. We charge exactly when `billed` is true. Everything else (every error, every replay, a provider that billed us but gave us garbage) is free to the customer.

**Dedupe value sent to the provider (`X-Call-Id`).** A fresh random value (`idto-` plus 128 random bits) per *logical lookup*, reused by that lookup's own retries only. Why not derive it from org + submission id + number?
1. The provider scopes keys to *our* account across all our customers, so a key derived from just the submission id would collide between customers; adding the org fixes that but leaks customer ids to a supplier for nothing.
2. The provider caches *whatever it answered under a key*, including `FAILED`. A deterministic key would turn "a repeat after an error is a fresh attempt" into "a repeat returns the same cached failure forever".
3. Our own `(org, submission id)` store already gives customer-facing idempotency, so the provider key only has to protect *our retries within one request*. A random per-lookup key does exactly that and nothing else.

**What is retried, and why.**

| Failure | Retry? | Reason |
|---|---|---|
| 5xx, connection error | yes, up to 3 attempts (0.25 s, 0.5 s backoff), same key | Provider bills only `DONE` and throttles; these are neither |
| 200 with truncated JSON | yes, same key | The reply was delivered and its key stored, so a retry returns the first answer unbilled |
| **Timeout** | **no** | The mock bills the lookup before it stalls, and the docs say the key is *not* stored after a timeout, so any retry (new key, as the docs advise) is billed again. We return `REGISTRY_TIMEOUT` and the customer repeats the same submission id |
| Throttle (`429` / `E388`) | no, `Retry-After` is passed through | The throttled call is itself billed to us; retrying before the delay only burns quota |
| `FAILED/E214`, `E117`, unknown shape | no | Deterministic |

Limits: 3.5 s per attempt, 11 s total (each attempt's timeout is clipped to what is left of the budget).

**Circuit breaker (bonus).** 3 consecutive failed requests (5xx, timeout, connection error) open it for 15 s: `REGISTRY_DOWN` 503 with `Retry-After`, provider not called. After 15 s a single probe goes through. Throttles and business failures never count. Replays are served even while it is open.

**Idempotency.** Keyed by `(org, submission id)`; stores successes only; replays return the original `data` and `message`. A conflicting body returns 409 without disturbing the stored entry. Concurrent duplicates wait on the first (should-do) and replay it; if the first errors, a waiter makes a fresh attempt.

**Provider payload shapes.** LLP records now arrive as `{entity_name, incorp_date: YYYY-MM-DD, entity_status}`; everything else as `{EntityName, IncorpDate: DD/MM/YYYY, EntityStatus}`. Keys are matched case and underscore insensitively; dates accept both formats. An unrecognised shape becomes an enveloped 502, never a crash.

**Assumptions** (no one to ask, decided and written down):
* Server timestamps in the log are in one timezone; I make no claim about which.
* "Provider rejects the number" (`E117`) is `MALFORMED_REQUEST` 400, free.
* A `NO_MATCH` replay is allowed ("successful validation" includes it) and a bad request never touches the store.
* A whitespace-only `X-Submission-Id` is treated as absent.
* `purpose` and `director_name` must be strings if present; anything else is `MALFORMED_REQUEST`.
* Unknown routes and methods return the envelope with `MALFORMED_REQUEST` (HTTP 400) so no framework error page escapes.
* For the legacy service, a missing `X-Org-Id` on `/charge-log` now returns the 400 envelope (the brief accepts this).
* State I added to the legacy service (submission cache, breaker) is held per provider client object, so replacing the client in a test or a config reload starts clean. `tests/conftest.py` also resets it explicitly.

## Tests

81 tests, all offline: `tests/test_wrapper.py` (every row of the outcome table, billing, submission ids, privacy), `tests/test_reliability.py` (timeouts via `httpx.MockTransport` and over a real socket, budget with a fake clock, retry safety, in-flight waiting with threads, breaker, **a reconciliation test over every mock mode**), `tests/test_service_regressions.py` (Part 3). The wrapper fixture reloads `wrapper/app.py` per test as shipped, which is why the suite takes about 80 s here.

## Real time spent

What the history shows: the code and documents were produced in one AI-assisted session on 22 Dec 2026. Build commits run from 20:33 to 20:52, with one documentation pass at 21:27; reading the brief, the starter pack and the log came before the first commit. The history is the record, not a 6 to 8 hour build.

My own time reading, re-verifying and rehearsing the code and documents for the live call: **[Shaurya: fill in your real hours here]**

## What is left / not done

* Not deployed anywhere; the customer reply assumes the patch is live before it is sent.
* The credit amounts in the RCA (INR 240 Sorrel, INR 18 BrightFerry) need finance sign-off.
* I could not confirm from the data whether the ~02:00 provider outage is scheduled (two nights only). Asking the provider is on the RCA action list.
* The breaker state is only visible through its effect; there is no health endpoint.
* Ledger and submission store are in memory (as the starter was). A real deployment needs a database with a unique constraint on `(org, submission id)` so replays survive restarts and multiple workers.
* The timeout is deliberately not retried: that trades a few customer-visible 504s for a guarantee against double billing. If the product wants fewer 504s, the next step is asking the provider for a lookup-status endpoint.
