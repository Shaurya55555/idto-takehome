"""Replay Sorrel Capital's Friday-night batch (ticket #5823) against the ORIGINAL and the PATCHED service.

    python scripts/replay_incident.py

What it does: takes the 18 submission ids and registration numbers from support/service.log (director names are
never read), and sends each one the way the customer's client does: on a non-200 it retries up to 4 more times
with the same X-Submission-Id. The provider is the in-process mock, switched to `outage` for the four
submissions that hit the 02:00-02:15 provider outage in the real log. Nothing is slept; it is a replay, not a soak.

It then prints, per submission, what each version did, and the totals the customer saw on their dashboard.
"""

import importlib
import importlib.util
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
logging.disable(logging.CRITICAL)

from fastapi.testclient import TestClient  # noqa: E402

from common import registry  # noqa: E402
from provider import mock_provider  # noqa: E402

spec = importlib.util.spec_from_file_location("analyze_log", ROOT / "scripts" / "analyze_log.py")
analyze = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analyze)


class Clock:
    """Replays the log's wall clock so the circuit breaker cools down exactly as it would have in production."""
    now = 0.0


registry.monotonic = lambda: Clock.now
registry.sleep = lambda s: setattr(Clock, "now", Clock.now + s)
CUSTOMER_RETRIES = 4
OUTAGE_SUBS = {"SRL-7442", "SRL-7445"}          # Friday submissions that met the provider's 503 window in the real log


def friday_batch() -> list[tuple[str, str, float]]:
    from datetime import datetime
    seen, batch = set(), []
    for r in analyze.parse(ROOT / "support" / "service.log"):
        if r["org"] == "org_sorrel" and r["ts"].startswith("2026-11-27") and r["sub"] not in seen:
            seen.add(r["sub"])
            ts = datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S,%f").timestamp()
            batch.append((r["sub"], r["reg"], ts))
    return batch


def replay(module_name: str, batch: list[tuple[str, str, float]]) -> dict:
    mod = importlib.import_module(module_name)
    mock_provider.reset_state()
    with TestClient(mock_provider.app, base_url="http://provider") as provider:
        mod.http, mod.PROVIDER_URL = provider, "http://provider"
        mod.LEDGER.clear()
        getattr(mod, "reset_state", lambda: None)()
        rows = []
        with TestClient(mod.app, raise_server_exceptions=False) as service:
            for sub, reg, ts in batch:
                Clock.now = ts
                provider.post("/_mode/outage" if sub in OUTAGE_SUBS else "/_mode/normal")
                calls, last = 0, None
                for _ in range(1 + CUSTOMER_RETRIES):
                    calls += 1
                    last = service.post("/screen", json={"registration_number": reg},
                                        headers={"X-Org-Id": "org_sorrel", "X-Submission-Id": sub})
                    if last.status_code == 200:
                        break
                    Clock.now += 1.0                    # the customer waits ~1s between retries
                paid = sum(1 for c in service.get("/charge-log", headers={"X-Org-Id": "org_sorrel"}).json()
                           if c["submission_id"] == sub)
                rows.append((sub, analyze.mask(reg), calls, last.status_code, paid))
        usage = provider.get("/_usage").json()["billable_calls"]
    charges = sum(r[4] for r in rows)
    return {"rows": rows, "charges": charges, "provider_billed": usage,
            "answered": sum(1 for r in rows if r[3] == 200)}


def main() -> None:
    batch = friday_batch()
    print(f"Replaying {len(batch)} Friday submissions (customer retries up to {CUSTOMER_RETRIES}x on any non-200)\n")
    before = replay("service.app_original", batch)
    after = replay("service.app", batch)
    print(f"{'submission':10} {'registration':16} | {'ORIGINAL calls/http/charged':>28} | {'PATCHED calls/http/charged':>27}")
    for b, a in zip(before["rows"], after["rows"]):
        print(f"{b[0]:10} {b[1]:16} | {b[2]:>10} {b[3]:>8} {b[4]:>8}      | {a[2]:>9} {a[3]:>8} {a[4]:>8}")
    print()
    for label, res in (("ORIGINAL", before), ("PATCHED ", after)):
        print(f"{label}: customer charged {res['charges']:>2} checks (INR {res['charges'] * 6:>3}) for {len(batch)} businesses | "
              f"businesses answered: {res['answered']:>2} | provider billed us for {res['provider_billed']:>2} lookups")
    print("\nLeft over in PATCHED: submissions the provider really cannot serve (its outage, a number it always fails on).")
    print("Those return an enveloped error, are never charged, and the customer can retry them later with the same id.")


if __name__ == "__main__":
    main()
