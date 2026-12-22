# Registry validation API v1

Check that a company registration number exists and get its public record. For developers integrating from a lender, marketplace or fintech back end.

Base URL: `https://<your-host>` (local: `http://127.0.0.1:8001`). Price: **INR 6.00** per check you receive an answer for. Failures are free.

## Quick start

```bash
curl -s https://<your-host>/v1/validate \
  -H 'Content-Type: application/json' \
  -H 'X-Org-Id: org_demo' \
  -H 'X-Submission-Id: batch-2026-11-27-0042' \
  -d '{"registration_number": "27BRKN2014PC481", "purpose": "vendor onboarding"}'
```

```json
{"status": "success", "error_code": null, "message": "Company found.",
 "data": {"registration_number_masked": "27**********481",
          "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
          "incorporated_on": "2014-03-17", "entity_status": "LIVE"},
 "billed": true}
```

## `POST /v1/validate`

| Header | Required | Meaning |
|---|---|---|
| `X-Org-Id` | yes | Your organisation id. |
| `X-Submission-Id` | no, strongly recommended | Your unique id for this business check. Makes retries safe and free (see below). Scoped to your org: nobody else's ids can collide with yours. |
| `Content-Type` | yes | `application/json` |

Body:

| Field | Required | Notes |
|---|---|---|
| `registration_number` | yes | Trimmed and uppercased by us, then must match `^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$` (state code, 4-letter name block, year, 2-letter entity type, serial). |
| `purpose` | no | Free text for your own audit trail. We never forward it, store it in our logs or return it. |

### Response envelope

Every response from `/v1/validate`, including every error, has exactly these keys:

| Key | Meaning |
|---|---|
| `status` | `"success"` or `"error"` |
| `error_code` | `null` when found, otherwise one of the codes below |
| `message` | Human readable. Do not parse it, use `error_code` |
| `data` | The company, or `null` |
| `billed` | `true` only if **this request** was charged |
| `replayed` | Present and `true` only on a replay |

`data` for a found company:

| Field | Example | Notes |
|---|---|---|
| `registration_number_masked` | `27**********481` | First 2 and last 3 characters visible |
| `entity_name` | `QUORVIN TEXTILES LLP` | |
| `incorporated_on` | `2014-03-17` | `YYYY-MM-DD` |
| `entity_status` | `LIVE` | e.g. `LIVE`, `STRUCK_OFF` |

### Outcomes and error codes

| Outcome | `error_code` | HTTP | `billed` | What to do |
|---|---|---|---|---|
| Company found | `null` | 200 | `true` | Use `data` |
| Well-formed number, no such company | `NO_MATCH` | 200 | `true` | A valid answer; the company is not on the register |
| Bad `X-Org-Id`, body missing or not JSON, number fails the format check, or the registry rejects the number | `MALFORMED_REQUEST` | 400 | `false` | Fix the request. **Do not retry unchanged** |
| Same `X-Submission-Id` already used with a different body | `SUBMISSION_CONFLICT` | 409 | `false` | Use a new id for a new check. **Do not retry** |
| Registry is rate limiting us | `REGISTRY_THROTTLED` | 429 | `false` | Wait for the `Retry-After` header (seconds), then retry |
| Registry reported an error or sent something unusable | `REGISTRY_FAILURE` | 502 | `false` | Retry later with the same `X-Submission-Id` |
| Registry did not answer in time | `REGISTRY_TIMEOUT` | 504 | `false` | Retry later with the same `X-Submission-Id` |
| Registry is down, we are failing fast | `REGISTRY_DOWN` | 503 | `false` | Wait for `Retry-After`, then retry |

Unknown paths and wrong methods also come back in the envelope (`MALFORMED_REQUEST`, 400).

### Examples

No match:

```json
{"status": "success", "error_code": "NO_MATCH", "message": "No company matches this registration number.",
 "data": null, "billed": true}
```

Bad input:

```json
{"status": "error", "error_code": "MALFORMED_REQUEST",
 "message": "registration_number must be 15 characters: 2 digits, 4 letters, 4 digits, 2 letters, 3 digits.",
 "data": null, "billed": false}
```

Replay (second call with the same `X-Submission-Id` and the same body):

```json
{"status": "success", "error_code": null, "message": "Company found.",
 "data": {"registration_number_masked": "27**********481", "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
          "incorporated_on": "2014-03-17", "entity_status": "LIVE"},
 "billed": false, "replayed": true}
```

## Safe retries: `X-Submission-Id`

The pair (`X-Org-Id`, `X-Submission-Id`) identifies one business check.

* **Same id, same body, after a success** (`null` or `NO_MATCH`): you get the original answer back with `billed: false` and `replayed: true`. No second charge, no second registry call. "Same body" means the registration number after trim and uppercase, and every other field exactly equal (`purpose` included).
* **Same id, a different body:** `SUBMISSION_CONFLICT`, 409, never charged.
* **Errors are not remembered.** A repeat after an error is a fresh attempt and can succeed.
* **Two requests with the same id at the same time:** the second waits for the first and returns its result as a replay. One charge in total. If the first fails, the waiting request makes a fresh attempt.
* We validate the request first. A repeat with a known id but an invalid request gets the `400`, not a replay.

## Billing

* A check costs INR 6.00 exactly when the response says `"billed": true`. Found and `NO_MATCH` are charged; every error and every replay is free.
* `GET /v1/billing` (header `X-Org-Id`, required) lists your charges. This is an internal read: plain JSON, not the envelope. Money values are strings with two decimals.

```bash
curl -s https://<your-host>/v1/billing -H 'X-Org-Id: org_demo'
```

```json
{"org_id": "org_demo", "currency": "INR", "total": "12.00",
 "charges": [{"submission_id": "s-1", "error_code": null, "amount": "6.00"},
             {"submission_id": null, "error_code": "NO_MATCH", "amount": "6.00"}]}
```

Without `X-Org-Id` you get the envelope with `MALFORMED_REQUEST` and HTTP 400.

## How we protect you from registry trouble (and what we retry)

Registry providers misbehave. These rules run inside the API so you do not have to rebuild them:

| Situation | What we do | Why |
|---|---|---|
| One attempt takes longer than **3.5 s** | Give up: `REGISTRY_TIMEOUT` 504. **No retry** | The registry may already have counted that lookup, and it does not remember the request key of a timed-out call, so a retry could be billed twice |
| Whole request exceeds **11 s** | Stop immediately | Hard upper bound for your batch |
| Registry 5xx, connection error, or a truncated reply | Retry up to **2 more times** (0.25 s then 0.5 s apart), reusing the same dedupe key | The registry does not bill these, and the key makes a repeat free even if the first did count |
| Registry throttles us (`429`/`E388`) | **No retry.** Return `REGISTRY_THROTTLED` with `Retry-After` | A throttled call is billed to us and retrying early only burns quota |
| Registry says the lookup failed for this number (`FAILED`) | **No retry** | Deterministic: it will fail the same way |
| 3 requests in a row fail on registry trouble (5xx, timeout, connection) | Open a **circuit breaker** for 15 s: answer `REGISTRY_DOWN` 503 immediately, with `Retry-After`. After 15 s one probe request goes through; success closes it | Failing fast beats making every customer wait for a dead registry. Replays are still served while it is open |

Dedupe key: every logical lookup sends the registry a fresh random key that is reused by its own retries only. It never contains your org id, submission id or registration number.

## Recommended client behaviour

```text
send X-Submission-Id (unique per business)       # makes everything below safe and free
2xx / NO_MATCH            -> done
400 / 409                 -> do not retry; fix the request or use a new id
429 / 503                 -> wait for the Retry-After header
502 / 504                 -> retry with the SAME id after a growing delay (2 s, 5 s, 15 s, with jitter)
still failing after that  -> park the item and retry it later (even the next run) with the same id
```

Do not retry in a tight loop (1 s apart, 4 times). A registry outage can last ten minutes, and tight retries only add load.

## Privacy

We never log a full registration number, director names or the registry's raw responses. The registration number in responses is masked. `purpose` is never sent upstream or returned.
