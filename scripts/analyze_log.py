"""Reproduce every number in docs/RCA.md from support/service.log.

    python scripts/analyze_log.py [path-to-log]

Output is aggregate only: registration numbers are masked and director names are never printed.
"""

import collections
import re
import sys
from pathlib import Path

PRICE = 6
LOG = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "support" / "service.log")
LINE = re.compile(r"^(\S+ \S+) (\w+) (\S+) (.*)$")


def parse(path: Path) -> list[dict]:
    reqs, cur = [], None
    for raw in path.read_text(encoding="utf8").splitlines():
        m = LINE.match(raw)
        if not m:
            continue
        ts, _level, logger, msg = m.groups()
        if msg.startswith("request received"):
            f = dict(re.findall(r"(\w+)=(.*?)(?= \w+=|$)", msg))
            cur = {"ts": ts, "org": f["org"], "sub": f["submission_id"], "reg": f["registration_number"],
                   "charged": False, "http_out": None, "provider_http": None, "body": ""}
            reqs.append(cur)
        elif msg.startswith("source_reply"):
            m2 = re.match(r"source_reply http=(\d+) elapsed_ms=(\d+) body=(.*)", msg)
            cur["provider_http"], cur["body"] = int(m2.group(1)), m2.group(3)
        elif msg.startswith("charge_booked"):
            cur["charged"] = True
        elif logger == "uvicorn.access":
            cur["http_out"] = int(msg.rsplit(" ", 1)[-1])
        elif logger == "uvicorn.error":
            cur["http_out"] = 500
    for r in reqs:
        b = r["body"]
        r["kind"] = ("PROVIDER_5XX" if r["provider_http"] and r["provider_http"] >= 500
                     else "E214_FAILED" if '"E214"' in b
                     else "LLP_SCHEMA_500" if '"entity_name"' in b
                     else "NO_MATCH" if '"entity": null' in b else "OK")
        r["legit"] = r["kind"] in ("OK", "NO_MATCH")  # customer actually got an answer worth paying for
    return reqs


def mask(reg: str) -> str:
    return reg[:2] + "*" * 10 + reg[-3:]


def summarise(label: str, rows: list[dict]) -> None:
    subs = {r["sub"] for r in rows}
    charged = sum(r["charged"] for r in rows)
    legit_subs = {r["sub"] for r in rows if r["legit"]}
    over = charged - len(legit_subs)
    print(f"\n== {label} ==")
    print(f"  calls to us: {len(rows)}   distinct submission ids (businesses): {len(subs)}")
    print(f"  charges booked: {charged}  = INR {charged * PRICE}")
    print(f"  businesses that got a usable answer: {len(legit_subs)}  -> should have been charged {len(legit_subs)} (INR {len(legit_subs) * PRICE})")
    print(f"  over-charge: {over} charges = INR {over * PRICE}")
    print("  by cause:", dict(collections.Counter((r["kind"], "charged" if r["charged"] else "free") for r in rows)))
    print("  provider DONE lookups we paid for:", sum('"state": "DONE"' in r["body"] for r in rows))


def main() -> None:
    reqs = parse(LOG)
    print(f"parsed {len(reqs)} requests from {LOG.name}")
    for org in sorted({r["org"] for r in reqs}):
        for day in sorted({r["ts"][:10] for r in reqs if r["org"] == org}):
            summarise(f"{org} {day}", [r for r in reqs if r["org"] == org and r["ts"].startswith(day)])
    summarise("ALL", reqs)

    print("\n== provider 503 window (first/last 503 per day) ==")
    for day in sorted({r["ts"][:10] for r in reqs}):
        t = [r["ts"][11:19] for r in reqs if r["ts"].startswith(day) and r["kind"] == "PROVIDER_5XX"]
        if t:
            print(f"  {day}: {t[0]} .. {t[-1]}  ({len(t)} calls, none charged)")
    print("  nearest healthy calls around the window:")
    for day in sorted({r["ts"][:10] for r in reqs}):
        around = [r for r in reqs if r["ts"].startswith(day) and "01:50" <= r["ts"][11:16] <= "02:30" and r["kind"] != "PROVIDER_5XX"]
        for r in around:
            print(f"    {r['ts'][:19]} {r['org']} {r['kind']}")

    print("\n== LLP / PC split: does the schema bug depend on time of day? ==")
    ll = [r for r in reqs if r["kind"] == "LLP_SCHEMA_500"]
    print(f"  LLP schema failures: {len(ll)} calls across orgs {sorted({r['org'] for r in ll})}, "
          f"hours {sorted({r['ts'][11:13] for r in ll})}")
    print("  every LLP submission, in time order -> the provider changed the LLP payload between Thu 14:59 and Fri 01:03:")
    seen = set()
    for r in reqs:
        if r["reg"][10:12] == "LL" and r["sub"] not in seen:
            seen.add(r["sub"])
            print(f"    {r['ts'][:19]} {r['org']:15} {r['sub']:9} {mask(r['reg'])} -> {r['kind']}")

    print("\n== retry behaviour (calls per submission id) ==")
    per = collections.Counter(r["sub"] for r in reqs)
    print("  ", dict(collections.Counter(per.values())), "(calls -> number of submission ids)")
    gaps = []
    by_sub = collections.defaultdict(list)
    for r in reqs:
        by_sub[r["sub"]].append(r["ts"])
    from datetime import datetime
    fmt = "%Y-%m-%d %H:%M:%S,%f"
    for ts in by_sub.values():
        for a, b in zip(ts, ts[1:]):
            gaps.append((datetime.strptime(b, fmt) - datetime.strptime(a, fmt)).total_seconds())
    print(f"   gap between retries: min {min(gaps):.2f}s  max {max(gaps):.2f}s  (customer says '1 second apart')")

    print("\n== PII in the log (what we must stop logging) ==")
    text = LOG.read_text(encoding="utf8")
    print("  full registration numbers on 'request received' lines:", len(re.findall(r"registration_number=\d{2}[A-Z]{4}", text)))
    print("  director_name values logged:", len(re.findall(r"director_name=\S", text)))
    print("  raw provider bodies logged (source_reply ... body=):", len(re.findall(r"source_reply .* body=", text)))


if __name__ == "__main__":
    main()
