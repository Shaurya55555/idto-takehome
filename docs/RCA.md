# RCA: Ticket #5823, "Registry check API down every night" (Sorrel Capital)

Audience: our engineers. Evidence: `support/service.log` (line numbers below), `service/app_original.py` (the code that ran), `provider/PROVIDER_DOCS.md`.
Every number here is reproducible: `python scripts/analyze_log.py`. The fix is demonstrated on the real batch by `python scripts/replay_incident.py` (output in `docs/evidence/replay_incident.txt`).
Log timestamps carry no timezone; times below are "server time".

## Summary

The customer's reading ("your servers go down at night, we are charged for checks that failed") is half right and half a coincidence.

* The servers did not go down. The nightly pattern exists only because Sorrel calls us only at night.
* Four separate defects in our service produced the pain. One of them (LLP payload change) started between Thu 14:59 and Fri 01:03 and also broke daytime traffic for another customer.
* The customer was over-charged on both nights, mostly by our own bug amplified by their retries (4 retries, ~1.3 to 1.8 s apart).
* There was also a short provider outage around 02:00 on both nights. It cost nobody money but was the only part that really looked like "down at night".

## Impact

| Org / night | Businesses | Calls to us | Charges booked | Businesses that got a usable answer | Charges that should exist | Over-charge |
|---|---|---|---|---|---|---|
| Sorrel, Thu 26 Nov | 16 | 28 | 18 (INR 108) | 13 | 13 | **5 = INR 30** |
| Sorrel, Fri 27 Nov | 18 | 54 | **44 (INR 264)** | 9 | 9 | **35 = INR 210** |
| BrightFerry, Thu | 6 | 6 | 6 | 6 | 6 | 0 |
| BrightFerry, Fri (daytime) | 7 | 7 | 7 (INR 42) | 4 | 4 | **3 = INR 18** |
| **Total** | 47 | 95 | 75 (INR 450) | 32 | 32 | **43 = INR 258** |

* Matches the ticket: 44 charges for an 18-business batch on Friday.
* Sorrel: 40 wrong charges = **INR 240** to credit. BrightFerry never complained but was hit too: 3 wrong charges = **INR 18** to credit proactively.
* Failed batch items: Thursday 3 of 16 businesses (2 outage, 1 provider failure). Friday 9 of 18 (6 LLP bug, 2 outage, 1 provider failure).
* Our own supplier cost: the provider billed us for 64 `DONE` lookups in the log to serve 32 businesses. The 32 extra are exactly the LLP calls whose answer we threw away and re-requested (30 Sorrel + 2 BrightFerry).
* Privacy: all 95 request lines in the log contain a full registration number and a director name, and all 95 reply lines contain the provider's raw body (RC5).

## Timeline (server time)

| When | What | Evidence |
|---|---|---|
| Wed 25 Nov 18:32 | Service v2.9.4 starts (1 worker) | line 1 |
| Thu 26 Nov 00:50 to 03:27 | Sorrel batch #1, 16 businesses. LLP records still parse (5 LLP answered fine) | lines 2 to 103 |
| Thu 02:04:39 to 02:14:04 | Provider returns HTTP 503 HTML to 10 calls (SRL-7323, SRL-7326, 5 attempts each). Healthy before (01:57) and after (02:26) | lines 30 to 59 |
| Thu 02:34:49 | SRL-7332 returns provider `FAILED/E214`. We charge it 5 times | lines 64 to 83 |
| Thu 14:59:07 | **Last** LLP lookup that parses: `{"EntityName", "IncorpDate": "17/03/2014"}` (BrightFerry BFL-243) | lines 124 to 127 |
| (between those two lines) | Provider changes the LLP payload shape | |
| Fri 27 Nov 01:03:58 | **First** LLP lookup after the change: `{"entity_name", "incorp_date": "2012-03-17"}`. `KeyError: 'EntityName'`, HTTP 500, charge already booked | lines 132 to 140 |
| Fri 01:03 to 03:37 | Six Sorrel LLP businesses fail identically, 5 attempts each (SRL-7424, 7430, 7436, 7448, 7457, 7469) | e.g. lines 181 to 225 |
| Fri 02:02:52 to 02:13:30 | Provider 503 window again (SRL-7442, SRL-7445). Both ticket examples are from this night but are *different* causes: 7430 is RC1, 7442 is RC4 | lines 279 to 308 |
| Fri 02:35:50 | SRL-7451 `E214` again, same number as Thursday's SRL-7332, 5 more charges | lines 354 to 373 |
| Fri 11:02:00 and 13:52:32 | **Daytime** LLP failures for BrightFerry (BFL-245, BFL-248). Disproves "down at night" | lines 488 to 496, 505 to 513 |
| Fri 12:53:53 | BrightFerry BFL-247 `E214`, charged | lines 501 to 504 |
| Sat 28 Nov 11:40 | Ticket received | ticket.md |

## Root causes

### RC1: the provider's LLP payload changed and our parser assumed one shape (HTTP 500s)

* Evidence: `service/app_original.py:63` reads `entity["EntityName"]`. LLP replies after the change carry `entity_name`, `incorp_date` (ISO) and `entity_status` instead of `EntityName`, `IncorpDate` (DD/MM/YYYY), `EntityStatus` (line 133, line 182). Result: `KeyError: 'EntityName'` (line 139), `POST /screen ... 500` (line 140).
* All 32 LLP calls that got a `DONE` reply after the change failed this way (6 Sorrel businesses x 5 attempts, 2 BrightFerry x 1); all 8 LLP businesses before it succeeded. Non-LLP entities were never affected.
* The exception is unhandled, so the customer got a framework 500 instead of our envelope, which is also why their client treated it as "server down".
* The provider docs document only the PascalCase shape (`PROVIDER_DOCS.md`), so there was no warning and nothing in our tests exercised the other shape.

### RC2: we charged for "reached the provider", not for "delivered an answer"

* Evidence: `app_original.py:67-68` books the charge in a `finally` block, so it runs on success, on `return source_fault(billed=True)` (line 53-54) and on the unhandled `KeyError` from RC1. Log pairs: `source_reply ... KeyError` followed by `charge_booked` (lines 133-134, 182-183).
* Two concrete consequences:
  * RC1 failures were charged (the customer received a 500 and paid INR 6).
  * Provider `FAILED/E214` replies were charged and also labelled `"billed": true` on a 502 (lines 64-67). Per the provider docs, a `FAILED` lookup is not billed to us, so we also charged the customer for something that cost us nothing.
* `E214` is deterministic for that registration number: the same number failed on Thursday (SRL-7332) and Friday (SRL-7451) and for BrightFerry (BFL-247 with a different number ending `777`). Retrying cannot help.

### RC3: no idempotency on `X-Submission-Id`, so every retry was a new charge (and a new provider bill)

* Evidence: `app_original.py:42-44` receives `x_submission_id` and only logs and stores it (line 28 onward); nothing looks it up. The log shows 12 submission ids sent 5 times each (`analyze_log.py`: `{1: 35, 5: 12}`), ~1.3 to 1.8 s apart, matching the customer's "4 retries, one second apart".
* Multiplies RC1 and RC2: 6 LLP businesses x 5 attempts = 30 charges, plus 5 for E214 on Friday, plus 8 ok and 1 no-match = **44**.
* The call to the provider carries no `X-Call-Id` (line 46), so each retry was also a *new billable lookup* upstream (provider docs: a new or missing key is billed). We paid the provider 5 times for answers we discarded.

### RC4: no resilience to a short provider outage (the part that really looked like "down at night")

* Evidence: every one of the 20 HTTP 503 HTML replies falls in 02:04:39 to 02:14:04 (Thu) and 02:02:52 to 02:13:30 (Fri). Calls at 01:57 and 02:26 on Thursday and 01:55 and 02:27 on Friday reach the provider normally. We returned 502 `REGISTRY_FAILURE`, not billed (correct, e.g. lines 31-32). The raw 503 body is logged.
* Why the customer saw "a large part of the batch" fail: their five attempts for one business span about 6 s, well inside a ~10 minute window. All five fail, the business is dropped. We neither retried sensibly nor told them how long to wait.
* Impact is 4 businesses (SRL-7323, 7326, 7442, 7445), zero money.
* What we do **not** know: whether this window is recurring or scheduled on the provider's side. Two nights is a hint, not proof. Action item: ask the provider for their maintenance calendar.
* Latent amplifier: the shared HTTP client has a **45 second** timeout (`app_original.py:19`). With a stalled provider each call would hold a worker for 45 s (the mock's `slow` mode stalls 14 s).

### RC5 (hygiene, found while reading): personal data in logs

* `app_original.py:43-44` logs the full registration number and the director name on every request; line 47-48 logs the provider's raw body. 95 of 95 requests. A director name is personal data. We would hand it to anyone who can read logs.

## What it was not

* Not "our servers go down at night". The service logged a healthy request at 02:26 on Thursday and 02:27 on Friday (a 500 from RC1, but the process was up and answering).
* Not scheduled maintenance on our side. We cannot rule out a provider schedule (RC4).
* Not the customer's client. Retrying with the same id is correct and standard; our API turned that into repeated charges.

## Fix (shipped in `service/app.py`, shared core in `common/registry.py`)

| Cause | Change | Test |
|---|---|---|
| RC1 | `normalise_entity()` accepts both shapes (key matching is case and underscore insensitive, dates parsed as DD/MM/YYYY or ISO). Anything still unrecognised becomes an enveloped `REGISTRY_FAILURE` 502, never a crash. `/screen` response shape and `DD/MM/YYYY` unchanged | `test_rc1_llp_record_is_served_with_unchanged_response_shape` |
| RC2 | `billed=True` is decided in exactly one place, after a usable answer is in hand; the charge is booked there. Provider `FAILED` and every error are free | `test_rc2_provider_failure_is_not_charged` |
| RC3 | Idempotency on `(X-Org-Id, X-Submission-Id)`: replays return the original body, `billed:false`, `replayed:true`, no charge, no provider call. Different body means 409. Concurrent duplicates wait for the first. One fresh `X-Call-Id` per logical lookup, reused by internal retries | `test_rc3_retries_with_same_submission_id_are_charged_once` (also asserts the provider billed us once) |
| RC4 | Per-attempt timeout 3.5 s, total budget 11 s, up to 3 attempts on 5xx/connect errors/truncated JSON only, circuit breaker (fail fast with `REGISTRY_DOWN` and `Retry-After`). Timeouts are not retried (see README: they may already be billed upstream) | `test_rc4_transient_provider_error_is_retried_inside_the_service`, `tests/test_reliability.py` |
| RC5 | Log lines carry org, submission id, masked number (`27**********481`), outcome, attempts, latency. No director name, no raw body, no full number | `test_rc5_logs_contain_no_registration_number_director_or_raw_body` |

Before/after proof:

* Regression tests, before the fix (`docs/evidence/before_fix.txt`): 15 failed, 2 passed on `service/app_original.py`. After: 17 passed.
* Replay of Friday's real batch (`docs/evidence/replay_incident.txt`): original charges **44 (INR 264)** and the provider bills us for 39 lookups; patched charges **15 (INR 90)** for the 15 businesses answered, and the provider bills us for 15. The 3 left unanswered are the 2 outage businesses and the number the provider always fails on. They are free and can be re-sent with the same id.

## How we stop it recurring

1. **Billing invariant as a test and a monitor.** `charges == businesses answered` is now asserted. Add a daily job comparing our provider bill (`/_usage` equivalent, 64 here) with customer charges (32 here). A 2:1 ratio would have flagged this on day one.
2. **Provider contract tests.** Keep a fixture for each documented *and each observed* payload shape. A new unrecognised shape already degrades to a clean 502 instead of a 500; alert on `unrecognised_entity_shape` log reasons.
3. **Alerts on the symptoms we missed:** any 5xx from `/screen` or `/v1/validate`, any submission id seen more than twice, any provider 5xx burst, breaker open.
4. **Provider management:** ask for the maintenance schedule and a change notice for payload changes; ask for credit for the 32 discarded lookups.
5. **Customer guidance in the API doc** (`docs/API.md`): backoff schedule, never retry 4xx, honour `Retry-After`, reuse the submission id.
6. **Logging policy test:** a regression test fails the build if a full registration number, director name or provider body reaches the logs.
7. **Credits:** Sorrel INR 240, BrightFerry INR 18 (needs finance sign-off).

## Open questions

* Is the ~02:00 provider outage a schedule? (ask provider)
* Did any other org send LLP lookups after Fri 01:03? The log excerpt covers only two orgs; query the ledger for `charge_booked` rows that follow an `ERROR` line for the full list.
* Was the provider's payload change announced? If so, who received it?
