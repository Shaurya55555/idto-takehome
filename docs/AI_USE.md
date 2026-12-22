<!-- EDIT BEFORE SUBMITTING: drafted from what actually happened in the build session. Read it, correct anything that is not how you
     remember it, add prompts you used yourself, and be ready to talk through every item on the call. Delete this comment. -->
# AI use log

Tool: Claude Code (Sonnet 5.5) driving the whole build in this repo, with me reviewing. Every commit in the history was made in that session.

## The prompts that mattered

1. **"tell me what the assignment is about"** (brief PDF + starter zip attached). Made the AI read the PDF, unzip the pack and the ticket, and decompose the work into Parts, priorities and hidden traps before writing code. It surfaced the two traps I would otherwise have found late: the provider's `X-Call-Id` is scoped to our whole account and is not stored after a timeout.
2. **"have all the necessary things listed in the assignment, must have some x factor so the chances of the next round increase, and it should showcase a good assignment."** Set the bar: every listed deliverable first, then extras that prove claims instead of asserting them. Result: `scripts/replay_incident.py` (replays the real Friday batch against old and new service), `scripts/analyze_log.py` (every RCA number is reproducible), a reconciliation test across all provider modes.
3. **"use Claude Chrome where necessary and you have all the permission for building the project"** (+ **"make it"**). Gave the AI room to run servers, curl them and commit as it went. It never needed the browser: the brief is fully offline.
4. **The brief's constraints, held against the AI:** commit per Part, never squash, keep the original service first. Order in the history: original saved, then red regression tests, then the fix.

## Where the AI output was wrong or risky, and how it was caught

* **A misleading "fixed" number.** The first replay of the Friday batch showed the patched service charging 7 checks and failing 11 healthy businesses with `REGISTRY_DOWN`. Cause: the replay ran in milliseconds, so the circuit breaker never reached its 15 s cooldown. I caught it because the table said 7 answered where my hand count of the log said 15. Fixed by replaying the log's own clock. Lesson: a green-looking summary can be the wrong scenario.
* **Risky design the AI nearly took from the docs.** The provider docs literally say "send the retry with a new `X-Call-Id`" after a timeout. Following that would double-bill us. Reading `mock_provider.py` showed `billable_calls` is incremented *before* the stall sleep, so a timed-out lookup is already counted. Policy: never retry a timeout.
* **A silent diff explosion.** A scripted edit of `common/envelope.py` rewrote CRLF line endings and turned a 2-line change into 65. Caught with `git diff --stat`, reverted, redone with a precise edit.
* **A test that was wrong, not the code.** The log-privacy test banned the string "Service Unavailable", which httpx itself logs as the status phrase. The test, not the product, was too strict.
* **Tests written by the same AI as the fix.** I did not trust the green run, so the regression suite was run against `service/app_original.py` first: 15 red, all on assertions about status, `billed`, charges and log text (`docs/evidence/before_fix.txt`).

## What I chose not to delegate

* **The billing and retry policy** (what is retried, what is never retried, and why a timeout is not). Money rules need a human owner. Written down in README and `docs/API.md`.
* **The customer reply and the credit amount.** The AI drafted; what we promise a customer (INR 240) is a business call, flagged as needing sign-off.
* **Verifying the evidence myself.** Line numbers in `docs/RCA.md`, the 44 vs 9 count and the timeline, checked against `support/service.log`.
* **This log, the stuck log, the real time spent, and pushing/sharing the repo.** They have to be mine.
