import json
import sys
from pathlib import Path

try:
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except (OSError, ValueError, IndexError) as exc:
    raise SystemExit(f"Invalid result file: {exc}")

if not isinstance(payload, (dict, list)) or not payload:
    raise SystemExit("No structured result returned")

no_match = False
if isinstance(payload, dict):
    if (payload.get("success") is False
        or payload.get("status") in ("error", "failed")
        or ("raw" in payload and payload["raw"] is None)):
        raise SystemExit("Upstream did not return a successful result")
    if payload.get("decoded") == {"1": 1, "2": {"1": 0}}:
        raise SystemExit("Empty flight details")
    if payload.get("found") is False:
        coverage = payload.get("coverage")
        no_match = (
            coverage == "bounded_aircraft_observation"
            and "observation" in payload and payload["observation"] is None
            and bool(payload.get("query_adshex")) and bool(payload.get("query_flight"))
        ) or (
            coverage == "bounded_flight_search"
            and payload.get("observations") == []
            and payload.get("total_observations") == 0
            and bool(payload.get("query"))
        )
        if not no_match:
            raise SystemExit("Unrecognized or inconsistent negative result")

def counts(obj, path="result"):
    if isinstance(obj, list):
        print(f"{path}: {len(obj)} records")
        return True
    if isinstance(obj, dict):
        found = False
        for k, v in obj.items():
            if k in ("raw", "type_definition", "schema"):
                continue
            if k == "pos" and isinstance(v, dict):
                print(f"{path}.{k}: {len(v)} points")
                found = True
            elif isinstance(v, (list, dict)):
                found = counts(v, f"{path}.{k}") or found
        return found
    return False

print("--------------- SCRAPER SUMMARY ----------------")
if no_match:
    print("No matching observation (valid search result)")
elif not counts(payload):
    print("Structured response objects: 1 (not a verified row count)")
print("------------------------------------------------")
