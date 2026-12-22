<!-- EDIT BEFORE SUBMITTING: check every line against what you actually did and can explain on the call, then delete this comment. -->
# AI use

I used Claude Code as a pair programmer for this repo and reviewed every change. The decisions that carry risk (money, retries, what we tell the customer) are mine.

## Prompts that shaped the work

1. **Scope first.** I gave it the brief and starter pack and asked it to break the assignment into parts, priorities and traps before any code. This surfaced two provider facts that drove the design: the dedupe key is scoped to our whole account, and it is not stored after a timeout.
2. **Deliverables plus proof.** I asked for every listed deliverable, and for each claim to be backed by something runnable rather than stated. That produced the log-analysis script behind the RCA numbers, the replay of the real Friday batch, and a test that reconciles customer charges with provider usage across every mode.
3. **Process constraints from the brief.** Commit per Part, never squash, keep the original service untouched, write the failing regression tests before the fix.

## Where AI output was wrong or risky

* **A misleading result.** The first replay of the Friday batch showed the patched service failing 11 healthy businesses. The circuit breaker never cooled down because the replay ran in milliseconds. I caught it because the answered count (7) did not match my own count from the log (15), and fixed it by replaying the log's clock.
* **A risky retry.** The provider docs advise retrying a timed-out call with a new key. Reading the mock showed the lookup is billed before it stalls, so that retry would bill twice. Policy: never retry a timeout.
* **Tests written by the same tool as the fix.** I did not accept a green run at face value. I ran the suite against the original code first: 15 failures, all on status, `billed`, charges or log content.
* **Smaller slips:** a scripted edit that rewrote line endings (65-line diff for a 2-line change, caught with `git diff --stat`), and a log test stricter than the product behaviour.

## What I kept for myself

* The billing and retry policy: what is retried, what never is, and why. It is written down in the README and `docs/API.md`.
* The customer reply and the credit amount, which are business decisions.
* Checking the RCA evidence against `support/service.log` line by line.
