import asyncio, hashlib, io, json, shlex, zipfile, os, re, shutil, tempfile, time, uuid
from asyncio.subprocess import PIPE, STDOUT, DEVNULL
from pathlib import Path
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

MODEL = os.getenv("MODEL", "claude-sonnet-5-5")
KEYS = {k: os.getenv(k + "_API_KEY", "") for k in ("GEMINI", "GROQ", "ANTHROPIC")}
MODELS = {"GEMINI": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"), "GROQ": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"), "ANTHROPIC": MODEL}
MAX_TRIES = int(os.getenv("MAX_TRIES", "4"))
BUILD_T = int(os.getenv("BUILD_TIMEOUT", "420"))
RUN_T = int(os.getenv("RUN_TIMEOUT", "120"))
COOLDOWN = int(os.getenv("COOLDOWN", "30"))
MAX_MB = 100
URL_RE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+?(\.git)?/?$")
SYSTEM = """You make Python repositories run inside Docker. Reply with ONLY a JSON object:
{"dockerfile": "...", "verify": "...", "notes": "one sentence"}
Rules: the Dockerfile must WORKDIR /app, COPY . /app, install any system packages with apt-get and all Python dependencies, and must not start a long-running process. "verify" is one shell command that proves the project works: prefer its own test suite (e.g. pytest -x -q), otherwise an import or CLI --help smoke test. It must finish in under 2 minutes and must not need network access.
Always install the test runner explicitly (for example pip install pytest) and any test dependencies, since a project's "tests" extra may not exist. Read pyproject.toml, setup.cfg, tox.ini and requirements*.txt for test dependencies. Prefer "python -m pytest" over bare "pytest"."""

app = FastAPI()
runs, last = {}, {}
sem = asyncio.Semaphore(int(os.getenv("CONCURRENCY", "1")))

STATS_F = Path(__file__).parent / "stats.json"
S = json.loads(STATS_F.read_text()) if STATS_F.exists() else {}
for _k, _v in {"visits": 0, "visitors": [], "runs": 0, "success": 0, "repaired": 0, "bench_runs": 0, "seconds": 0,
               "yes": 0, "no": 0, "urls": [], "recent": [], "cats": {}, "by_attempt": {}}.items():
    S.setdefault(_k, _v)

RUNS_DIR = Path(__file__).parent / "data" / "runs"; RUNS_DIR.mkdir(parents=True, exist_ok=True)

def save():
    tmp = STATS_F.with_suffix(".tmp"); tmp.write_text(json.dumps(S)); tmp.replace(STATS_F)

def record(rid, d):  # real counters only: one count per finished run
    r = runs[rid]
    if r.get("counted"): return
    r["counted"] = True
    ok = d.get("status") == "success"
    secs = int(time.time() - r["t0"])
    S["runs"] += 1; S["bench_runs"] += int(r["bench"]); S["success"] += int(ok)
    S["repaired"] += int(ok and d.get("attempts", 1) > 1); S["seconds"] += secs
    if r["url"] not in S["urls"]: S["urls"].append(r["url"])
    if ok: S["by_attempt"][str(d.get("attempts"))] = S["by_attempt"].get(str(d.get("attempts")), 0) + 1
    else:
        c = d.get("category", "infra_or_input"); S["cats"][c] = S["cats"].get(c, 0) + 1
    (RUNS_DIR / f"{rid}.json").write_text(json.dumps({"url": r["url"], "date": time.strftime("%Y-%m-%d"), **d,
        "atts": [e for e in r["events"] if e["type"] == "attempt"]}))
    S["recent"] = ([{"url": r["url"], "status": d.get("status"), "attempts": d.get("attempts"), "seconds": secs}] + S["recent"])[:8]
    save()

def emit(rid, type_, **d):
    if type_ == "result": d.update(sha=runs[rid].get("sha", ""), id=rid)
    runs[rid]["events"].append({"type": type_, **d})
    if type_ == "result": record(rid, d)

async def sh(rid, args, timeout, cwd=None, cleanup=None):
    p = await asyncio.create_subprocess_exec(*args, cwd=cwd, stdout=PIPE, stderr=STDOUT)
    out = []
    async def pump():
        async for line in p.stdout:
            t = line.decode(errors="replace").rstrip()
            out.append(t); emit(rid, "log", text=t[:400])
        await p.wait()
    try:
        await asyncio.wait_for(pump(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        if cleanup:
            await (await asyncio.create_subprocess_exec("docker", "rm", "-f", cleanup, stdout=DEVNULL, stderr=DEVNULL)).wait()
        out.append(f"Timed out after {timeout}s"); emit(rid, "log", text=out[-1])
        return 124, out
    return p.returncode, out

def context(repo: Path):
    files = sorted(str(p.relative_to(repo)) for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts)[:80]
    parts = ["Files:\n" + "\n".join(files)]
    for n in ["README.md", "README.rst", "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "Makefile", "environment.yml"]:
        f = repo / n
        if f.exists():
            parts.append(f"--- {n} ---\n" + f.read_text(errors="replace")[:2500])
    return "\n\n".join(parts)

async def call(p, system, user, as_json):
    m = MODELS[p]
    async with httpx.AsyncClient(timeout=120) as c:
        if p == "GEMINI":
            cfg = {"maxOutputTokens": 2500}
            if as_json: cfg["responseMimeType"] = "application/json"
            r = await c.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                headers={"x-goog-api-key": KEYS[p]},
                json={"systemInstruction": {"parts": [{"text": system}]}, "contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": cfg})
            r.raise_for_status(); return r.json()["candidates"][0]["content"]["parts"][0]["text"]
        if p == "GROQ":
            r = await c.post("https://api.groq.com/openai/v1/chat/completions", headers={"Authorization": "Bearer " + KEYS[p]},
                json={"model": m, "max_tokens": 2500, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
            r.raise_for_status(); return r.json()["choices"][0]["message"]["content"]
        r = await c.post("https://api.anthropic.com/v1/messages", headers={"x-api-key": KEYS[p], "anthropic-version": "2023-06-01"},
            json={"model": m, "max_tokens": 2500, "system": system, "messages": [{"role": "user", "content": user}]})
        r.raise_for_status(); return r.json()["content"][0]["text"]

async def ask(system, user, as_json=True):
    errs = []
    for p in [k for k, v in KEYS.items() if v]:  # tries each provider that has a key, in order
        try:
            text = await call(p, system, user, as_json)
            return json.loads(re.search(r"\{.*\}", text, re.S).group(0)) if as_json else text
        except httpx.HTTPStatusError as e:
            errs.append(f"{p}: {e.response.status_code} {e.response.text[:200]}")
        except Exception as e:
            errs.append(f"{p}: {e}")
    raise RuntimeError(" | ".join(errs) or "no API key set")

async def run(rid, url):
    if sem.locked():
        emit(rid, "queued")
    tmp = Path(tempfile.mkdtemp(prefix="spinup-")); tag = f"spinup-{rid}"
    def fail(report, attempts=0, **kw):
        emit(rid, "result", status="failed", attempts=attempts, report=report, **kw)
    try:
        async with sem:
            repo = tmp / "repo"
            emit(rid, "stage", name="clone", attempt=1, max=MAX_TRIES)
            code, _ = await sh(rid, ["git", "clone", "--depth", "1", url, str(repo)], 90)
            if not code:
                p = await asyncio.create_subprocess_exec("git", "-C", str(repo), "rev-parse", "--short", "HEAD", stdout=PIPE, stderr=DEVNULL)
                runs[rid]["sha"] = (await p.stdout.read()).decode().strip()
            if code:
                return fail("Could not clone the repository. Check that it is public and the URL is correct.")
            if sum(p.stat().st_size for p in repo.rglob("*") if p.is_file()) > MAX_MB * 1e6:
                return fail(f"The repository is larger than {MAX_MB} MB, which is over this demo's limit.")
            base, failure, plan = context(repo), None, {}
            for n in range(1, MAX_TRIES + 1):
                emit(rid, "stage", name="plan", attempt=n, max=MAX_TRIES)
                user = base
                if failure:
                    user += (f"\n\nPrevious Dockerfile:\n{plan['dockerfile']}\nPrevious verify: {plan['verify']}\n"
                             f"It failed at the {failure[0]} step. Last output:\n" + "\n".join(failure[1]) +
                             "\nFix the root cause. Do not return the same Dockerfile again; change something that addresses this exact error. Return the full corrected JSON.")
                try:
                    plan = await ask(SYSTEM, user)
                    df = plan["dockerfile"]
                    if "pytest" in plan["verify"] and "pytest" not in df:
                        df += "\nRUN pip install --no-cache-dir pytest\n"  # safety net: always have the runner
                        plan["dockerfile"] = df
                    (repo / "Dockerfile").write_text(df)
                    emit(rid, "plan", n=n, dockerfile=df)
                except Exception as e:
                    return fail(f"The planning step failed: {e}", n)
                emit(rid, "stage", name="build", attempt=n, max=MAX_TRIES)
                code, out = await sh(rid, ["docker", "build", "-t", tag, "."], BUILD_T, cwd=str(repo))
                if code:
                    failure = ("build", out[-50:]); emit(rid, "attempt", n=n, stage="build", error="\n".join(out[-8:])); continue
                emit(rid, "stage", name="verify", attempt=n, max=MAX_TRIES)
                name = f"{tag}-{n}"
                code, out = await sh(rid, ["docker", "run", "--rm", "--name", name, "--network", "none",
                    "--memory", "1g", "--cpus", "1", "--pids-limit", "256", tag, "sh", "-c", plan["verify"]], RUN_T, cleanup=name)
                if code == 0:
                    return emit(rid, "result", status="success", attempts=n, dockerfile=plan["dockerfile"],
                                verify=plan["verify"], notes=plan.get("notes", ""))
                failure = ("verify", out[-50:]); emit(rid, "attempt", n=n, stage="verify", error="\n".join(out[-8:]))
            try:
                j = await ask('Reply ONLY JSON: {"category": "...", "explanation": "..."}. category must be exactly one of: missing_system_dependency, python_version_mismatch, needs_network, needs_database_or_service, needs_gpu_or_hardware, needs_secrets_or_config, broken_or_missing_tests, build_error, other. explanation: three plain sentences on why this Python repo could not be made to run and what a person would need to do next.',
                              f"Last failing step: {failure[0]}\n" + "\n".join(failure[1]))
                diag, cat = j["explanation"], j["category"]
            except Exception:
                diag, cat = f"Gave up after {MAX_TRIES} attempts. The last failure was at the {failure[0]} step; see the log.", "other"
            fail(diag, MAX_TRIES, dockerfile=plan.get("dockerfile", ""), verify=plan.get("verify", ""), category=cat)
    except Exception as e:
        fail(f"Unexpected error: {e}")
    finally:
        await (await asyncio.create_subprocess_exec("docker", "rmi", "-f", tag, stdout=DEVNULL, stderr=DEVNULL)).wait()
        shutil.rmtree(tmp, ignore_errors=True)
        runs[rid]["done"] = True

@app.post("/api/runs")
async def create(req: Request):
    body = await req.json()
    url = (body.get("repo_url") or "").strip()
    if not URL_RE.match(url):
        raise HTTPException(400, "Enter a public GitHub URL like https://github.com/owner/repo")
    if not any(KEYS.values()):
        raise HTTPException(500, "The server has no API key. Set GEMINI_API_KEY, GROQ_API_KEY or ANTHROPIC_API_KEY.")
    ip = req.headers.get("x-forwarded-for", req.client.host).split(",")[0].strip()
    wait = COOLDOWN - (time.time() - last.get(ip, 0))
    if wait > 0:
        raise HTTPException(429, f"Please wait {int(wait) + 1} seconds before starting another run.")
    last[ip] = time.time()
    rid = uuid.uuid4().hex[:10]
    runs[rid] = {"events": [], "done": False, "url": url, "t0": time.time(), "bench": req.headers.get("x-spinup-bench") == "1"}
    asyncio.create_task(run(rid, url))
    return {"id": rid}

@app.get("/api/runs/{rid}/events")
async def events(rid: str):
    r = runs.get(rid)
    if not r:
        raise HTTPException(404, "Run not found.")
    async def gen():
        i = 0
        while True:
            while i < len(r["events"]):
                yield f"data: {json.dumps(r['events'][i])}\n\n"; i += 1
            if r["done"] and i >= len(r["events"]):
                break
            await asyncio.sleep(0.3)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

@app.get("/api/benchmark")
async def benchmark():
    f = Path(__file__).parent / "results.json"
    return json.loads(f.read_text()) if f.exists() else {"rows": []}

@app.post("/api/visit")
async def visit(req: Request):
    ip = req.headers.get("x-forwarded-for", req.client.host).split(",")[0].strip()
    h = hashlib.sha256((os.getenv("STATS_SALT", "spinup") + ip).encode()).hexdigest()[:16]  # no raw IPs stored
    S["visits"] += 1
    if h not in S["visitors"]: S["visitors"].append(h)
    save(); return {}

@app.get("/api/stats")
async def stats():
    return {"runs": S["runs"], "success": S["success"], "repaired": S["repaired"], "bench_runs": S["bench_runs"],
            "repos": len(S["urls"]), "cats": S["cats"], "by_attempt": S["by_attempt"], "visitors": len(S["visitors"]), "yes": S["yes"], "no": S["no"], "recent": S["recent"]}

@app.post("/api/feedback")
async def feedback(req: Request):
    b = await req.json(); r = runs.get(b.get("id"))
    if not r or r.get("voted"):
        raise HTTPException(400, "Feedback already recorded.")
    r["voted"] = True; S["yes" if b.get("helpful") else "no"] += 1; save(); return {}

STATIC = Path(__file__).parent / "static"

@app.get("/app")
async def app_page(): return FileResponse(STATIC / "app.html")

@app.get("/r/{rid}")
async def result_page(rid: str): return FileResponse(STATIC / "app.html")

@app.get("/insights")
async def insights_page(): return FileResponse(STATIC / "insights.html")

@app.get("/api/result/{rid}")
async def result_json(rid: str):
    f = RUNS_DIR / f"{rid}.json"
    if not re.fullmatch(r"[0-9a-f]{10}", rid) or not f.exists():
        raise HTTPException(404, "Result not found.")
    return json.loads(f.read_text())

@app.get("/badge/{rid}.svg")
async def badge(rid: str):
    f = RUNS_DIR / f"{rid}.json"
    d = json.loads(f.read_text()) if re.fullmatch(r"[0-9a-f]{10}", rid) and f.exists() else {}
    ok = d.get("status") == "success"
    text = f"verified {d.get('date', '')} {d.get('sha', '')}".strip() if ok else "not verified"
    c = "#1E8E5A" if ok else "#C8372D"
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="230" height="22"><rect width="64" height="22" rx="4" fill="#10203A"/>'
           f'<rect x="64" width="166" height="22" rx="4" fill="{c}"/><rect x="64" width="8" height="22" fill="{c}"/>'
           f'<g fill="#fff" font-family="Verdana,sans-serif" font-size="11"><text x="10" y="15">spinup</text><text x="76" y="15">{text}</text></g></svg>')
    return Response(svg, media_type="image/svg+xml")

@app.get("/api/kit/{rid}.zip")
async def kit(rid: str, req: Request):
    f = RUNS_DIR / f"{rid}.json"
    if not re.fullmatch(r"[0-9a-f]{10}", rid) or not f.exists():
        raise HTTPException(404, "Result not found.")
    d = json.loads(f.read_text())
    if d.get("status") != "success":
        raise HTTPException(400, "Only verified runs get a kit.")
    name = d["url"].rstrip("/").split("/")[-1].removesuffix(".git")
    v = " ; ".join(x.strip() for x in d["verify"].splitlines() if x.strip())
    base = str(req.base_url).rstrip("/")
    files = {
        "Dockerfile": d["dockerfile"],
        ".devcontainer/devcontainer.json": json.dumps({"name": name, "build": {"dockerfile": "../Dockerfile", "context": ".."}}, indent=2),
        ".github/workflows/spinup-verify.yml": ("name: Spinup verify\non: [push, pull_request]\njobs:\n  verify:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n      - name: Build\n        run: docker build -t app .\n"
            f"      - name: Verify\n        run: |\n          docker run --rm app sh -c {shlex.quote(v)}\n"),
        "SPINUP.md": (f"# Running {name}\n\nVerified by Spinup on {d.get('date', '')} (commit {d.get('sha', '')}) in attempt {d.get('attempts')}.\n\n"
            f"## With Docker\n\n    docker build -t {name} .\n    docker run --rm {name} sh -c {shlex.quote(v)}\n\n"
            f"## Badge\n\n    [![Spinup verified]({base}/badge/{rid}.svg)]({base}/r/{rid})\n"),
    }
    if d.get("matrix"):
        files["SPINUP.md"] += "\n## Python versions tested\n\n" + "\n".join(f"- Python {v}: {'works' if st == 'pass' else 'fails'}" for v, st in d["matrix"].items()) + "\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, t in files.items(): z.writestr(k, t)
    return Response(buf.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="spinup-kit-{name}.zip"'})

VERSIONS = ["3.10", "3.11", "3.12", "3.13", "3.14"]
MX = set()

async def run_matrix(mid, rid, d):
    MX.add(rid)
    tmp = Path(tempfile.mkdtemp(prefix="spinup-mx-")); res = {}
    try:
        async with sem:
            repo = tmp / "repo"
            code, _ = await sh(mid, ["git", "clone", "--depth", "1", d["url"], str(repo)], 90)
            if code: raise RuntimeError("Could not clone the repository again.")
            m = re.search(r"^FROM\s+python:(\d+\.\d+)", d["dockerfile"], re.M)
            orig, two = (m.group(1) if m else ""), asyncio.Semaphore(2)
            async def one(v):
                if v == orig:
                    res[v] = "pass"; emit(mid, "cell", v=v, status="pass", note="Verified in the main run"); return
                async with two:
                    emit(mid, "cell", v=v, status="running")
                    w = tmp / f"w{v}"; shutil.copytree(repo, w)
                    (w / "Dockerfile").write_text(re.sub(r"^FROM\s+python:\S+", f"FROM python:{v}-slim", d["dockerfile"], count=1, flags=re.M))
                    tag = f"spinup-mx-{mid}-{v.replace('.', '')}"
                    code, out = await sh(mid, ["docker", "build", "-t", tag, "."], BUILD_T, cwd=str(w))
                    if not code:
                        code, out = await sh(mid, ["docker", "run", "--rm", "--name", tag, "--network", "none", "--memory", "1g", "--cpus", "1",
                                                   "--pids-limit", "256", tag, "sh", "-c", d["verify"]], RUN_T, cleanup=tag)
                    res[v] = "pass" if code == 0 else "fail"
                    emit(mid, "cell", v=v, status=res[v], note="" if code == 0 else (out[-1] if out else "failed")[:160])
                    await (await asyncio.create_subprocess_exec("docker", "rmi", "-f", tag, stdout=DEVNULL, stderr=DEVNULL)).wait()
            await asyncio.gather(*[one(v) for v in VERSIONS])
            f = RUNS_DIR / f"{rid}.json"; dd = json.loads(f.read_text()); dd["matrix"] = {v: res[v] for v in VERSIONS}; f.write_text(json.dumps(dd))
            emit(mid, "matrix", result=dd["matrix"])
    except Exception as e:
        emit(mid, "matrix_error", error=str(e))
    finally:
        MX.discard(rid); shutil.rmtree(tmp, ignore_errors=True); runs[mid]["done"] = True

@app.post("/api/matrix")
async def matrix(req: Request):
    rid = (await req.json()).get("id", "")
    f = RUNS_DIR / f"{rid}.json"
    if not re.fullmatch(r"[0-9a-f]{10}", rid) or not f.exists():
        raise HTTPException(404, "Result not found.")
    d = json.loads(f.read_text())
    if d.get("status") != "success":
        raise HTTPException(400, "Only verified runs can be checked.")
    if d.get("matrix"):
        return {"matrix": d["matrix"]}
    if rid in MX:
        raise HTTPException(409, "A version check for this result is already running.")
    if not re.search(r"^FROM\s+python:", d["dockerfile"], re.M):
        raise HTTPException(400, "This Dockerfile does not use a python base image, so versions cannot be swapped.")
    mid = uuid.uuid4().hex[:10]
    runs[mid] = {"events": [], "done": False, "url": d["url"], "t0": time.time(), "bench": False, "counted": True}
    asyncio.create_task(run_matrix(mid, rid, d))
    return {"id": mid}

app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
