# Code map for the live call

## One request, end to end (`POST /v1/validate`)

```
wrapper/app.py  _validate()
  1. X-Org-Id present?            -> else MALFORMED_REQUEST 400            (before anything else)
  2. parse_json_body()            -> not JSON / not object / bad types / regex fails -> 400
     trim + uppercase happens exactly once, here
common/registry.py  process()
  3. SubmissionStore.begin((org, sub), fingerprint)
        run       -> I own this lookup
        replay    -> original body, billed:false, replayed:true, NO provider call
        conflict  -> SUBMISSION_CONFLICT 409
        (same body already in flight -> wait on its Event, then replay; if it errored, I become the owner)
  4. call_provider()
        breaker.allow()? no -> REGISTRY_DOWN 503
        X-Call-Id = idto-<uuid4>  (one per lookup, reused by its own retries)
        attempt <= 3, each timeout = min(3.5, time left of 11 s)
        _classify(): 5xx/connect/truncated -> retry | timeout -> 504, no retry | 429/E388 -> 429 |
                     E117 -> 400 | E214/other FAILED -> 502 | DONE+entity -> normalise_entity() | DONE+null -> NO_MATCH
  5. success only: shape data, charge(), store result   <- the ONLY place billed becomes true
  6. finish(): errors are forgotten, waiters are released
common/registry.py  respond()   -> envelope (+ Retry-After)
```

## Where to look when asked "what if..."

| They ask | Look at | Test that shows it |
|---|---|---|
| Provider sends a new field name | `normalise_entity`, `_KEY_ALIASES` | `test_found_company_llp_record_uses_the_other_provider_shape`, `test_unrecognised_entity_shape_is_502_not_a_crash` |
| Raise or lower the retry count / backoff | `MAX_ATTEMPTS`, `BACKOFF` | `test_5xx_is_retried_with_backoff...`, `test_gives_up_after_max_attempts_and_is_free` |
| Retry timeouts? | `call_provider`, `except httpx.TimeoutException` | `test_provider_timeout_is_504_free_and_never_retried` |
| Breaker threshold / cooldown | `BREAKER_THRESHOLD`, `BREAKER_COOLDOWN`, `CircuitBreaker` | `tests/test_reliability.py` breaker section |
| Two customers, same submission id | `(org, sub)` key in `process` | `test_submission_ids_are_scoped_to_the_org` |
| Same id, `purpose` changed | `fingerprint()` includes every field | `test_other_fields_compare_exactly...` |
| Charge on a new outcome | `process()` success branch only | `test_billing_lists_charges...` |
| New log field | `log.info("validation ...")` in `process`; keep it PII free | `test_logs_never_contain...` |
| New provider mode ("what if it returns 200 with an empty body?") | `_classify` | add a case to `test_answers_that_must_not_be_retried_are_called_exactly_once` or the mode matrix |

## Likely hands-on: debug an unseen provider behaviour

1. `curl -s -X POST localhost:9000/_mode/<mode>` (or `X-Mock-Mode: <mode>` for one call), then hit the wrapper and read the log line: `validation org=.. outcome=.. attempts=.. reason=..`. `reason` names what the classifier saw (`http_503`, `unparseable_200`, `provider_E214`, `unrecognised_entity_shape`, `attempt_timeout`, `breaker_open`).
2. `curl localhost:9000/_usage`: provider's own count of billable lookups. It must equal the number of `billed:true` responses in normal and flaky modes.
3. Decide for the new behaviour: was the provider billed? (If unsure, do not retry.) Is it deterministic? (If yes, do not retry.) Does the customer have an answer? (If not, `billed:false`.)

## Numbers worth remembering

* Ticket: 18 businesses, 44 charges (INR 264), should be 9 (INR 54). Over-charge 35 = INR 210 (30 LLP bug, 5 provider `E214`).
* Over both nights and both orgs: 43 wrong charges = INR 258. Provider billed us 64 lookups for 32 answers.
* Provider 503 windows: Thu 02:04 to 02:14, Fri 02:02 to 02:13. LLP shape change between Thu 14:59 and Fri 01:03.
* After the fix, the replay: 44 to 15 charges, provider billing 39 to 15.
