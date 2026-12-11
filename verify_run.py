"""Check a finished run: python verify_run.py D:\\PSI_Kochi\\staged [manifest.json] [date.txt] [--sample]
--sample: a partial run, so a missing expected-date list is not counted as a failure.
Prints PASS/FAIL lines. Uses the newest manifest if none is named."""
import json, re, sys
from pathlib import Path
SAMPLE = "--sample" in sys.argv
sys.argv = [a for a in sys.argv if a != "--sample"]
root = Path(sys.argv[1]); fails = 0
def chk(ok, msg):
    global fails; fails += (not ok); print(("PASS  " if ok else "FAIL  ") + msg)
mf = Path(sys.argv[2]) if len(sys.argv) > 2 else max((root / "manifests").glob("*.json"))
m = json.loads(mf.read_text()); print("manifest:", mf)
chk(m["status"] == "complete", f"status = {m['status']}")
sc = m["scenes"]; dates = [s["date"] for s in sc]
chk(len(dates) == len(set(dates)), f"{len(sc)} scenes, one per date")
chk(len({s["track"] for s in sc}) == 1 and len({s["direction"] for s in sc}) == 1, "one relative orbit and direction")
cov = {s["date"]: s["slc"].get("swath_aoi_coverage") for s in sc}
print("      IW coverage of AOI per scene:", ", ".join(f"{d}={v}" for d, v in cov.items()))
vals = [v for v in cov.values() if v is not None]
chk(len(vals) == len(sc) and max(vals) - min(vals) <= 0.02,
    f"same sub-swath coverage on every scene ({min(vals):.0%} to {max(vals):.0%})" if vals else "sub-swath coverage recorded")
if vals and min(vals) < 0.99:
    print(f"note   the sub-swath holds only {min(vals):.0%} of the AOI: check this matches the original study")
chk(all(s["slc"].get("source") for s in sc), "download source recorded: " + ", ".join(sorted({s["slc"].get("source", "?") for s in sc})))
chk(all(s["orbit"]["uri"] and s["orbit"].get("sha256") for s in sc), "a precise orbit file with checksum for every scene")
chk(len(m["dem"]) > 0, f"{len(m['dem'])} DEM tiles recorded, {len(m['dem_missing'])} missing (ocean)")
for key in [s["slc"]["uri"] for s in sc] + [d["uri"] for d in m["dem"]]:
    p = Path(key.replace(m["request"]["dest"].rstrip("/\\"), str(root), 1)) if "://" not in key else None
    if p is not None and not (p.exists() and Path(str(p) + ".ok.json").exists()):
        chk(False, f"file or .ok.json sidecar missing: {p}")
chk(m.get("reference_date") or m.get("reference"), f"reference {m.get('reference_date', m.get('reference'))} ({m['reference_method']})")
want = None
if len(sys.argv) > 3:
    want = set("-".join(g) for g in re.findall(r"(\d{4})-?(\d{2})-?(\d{2})", Path(sys.argv[3]).read_text()))
elif m["request"].get("expect"):
    e = m["request"]["expect"]; want = set("-".join(g) for g in re.findall(r"(\d{4})-?(\d{2})-?(\d{2})", "\n".join(e) if isinstance(e, list) else Path(e).read_text()))
if want is None and SAMPLE: print("skip   no expected date list (sample run)")
elif want is None: chk(False, "no expected date list given (add \"expect\" to the request or pass date.txt)")
else: chk(want == set(dates), f"dates match the {len(want)} expected (missing {sorted(want-set(dates))}, extra {sorted(set(dates)-want)})")
for w in m["warnings"]: print("note  ", w)
print("\nOVERALL:", "PASS" if not fails else f"FAIL ({fails})")
