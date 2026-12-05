"""Run Spinup over repos.txt (one GitHub URL per line) and write results.md with real outcomes."""
import json, sys, time, urllib.request
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
rows, data = [], []
for url in [l.strip() for l in open("repos.txt") if l.strip()]:
    while True:
        req = urllib.request.Request(BASE + "/api/runs", json.dumps({"repo_url": url}).encode(), {"Content-Type": "application/json", "X-Spinup-Bench": "1"})
        try:
            rid = json.load(urllib.request.urlopen(req))["id"]; break
        except urllib.error.HTTPError as e:
            if e.code != 429: raise
            time.sleep(10)
    t0, res = time.time(), {}
    for line in urllib.request.urlopen(f"{BASE}/api/runs/{rid}/events"):
        if line.startswith(b"data:"):
            ev = json.loads(line[5:])
            if ev["type"] == "result": res = ev
    rows.append(f"| {url} | {res.get('status')} | {res.get('attempts')} | {int(time.time()-t0)}s |")
    data.append({"url": url, "status": res.get("status"), "attempts": res.get("attempts"), "seconds": int(time.time() - t0)})
    print(rows[-1])
ok = sum("| success |" in r for r in rows)
open("results.md", "w").write(f"Passed {ok} of {len(rows)}\n\n| Repo | Result | Attempts | Time |\n|---|---|---|---|\n" + "\n".join(rows) + "\n")
json.dump({"rows": data}, open("results.json", "w"))
