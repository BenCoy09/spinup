# Spinup

**An AI agent that gets any public Python repo running, and proves it.**

Paste a GitHub URL. Spinup reads the repo, writes a Dockerfile, builds it, runs the project's tests in a locked-down sandbox, and reads its own errors to repair the plan. It reports "working" only when the tests actually pass. Then it hands you a permanent proof page, a README badge, and a kit a maintainer can merge.

Built for the Zyrelyx Global AI Hackathon.

- **Live demo:** [add live URL]
- **Demo video:** [add video URL]

[add screenshot of the app page: docs/app.png]

## The problem

Most GitHub projects do not run on the first try: missing system packages, the wrong Python version, setup steps that rotted. Getting a repo working is slow, and "it installed" is not the same as "it works". Spinup treats a passing test run in a clean sandbox as the only proof.

## What it does

| Feature | What you get |
|---|---|
| **Agent loop** | Clone, plan, build, verify. On failure it reads the error and rewrites the plan, up to 4 attempts. |
| **Visible repair** | Every failed attempt is shown with its error, plus a diff of what the agent changed in the Dockerfile. |
| **Proof pages** | Each run gets a permanent page at `/r/<id>` with the log, attempts, Dockerfile, commit and date. |
| **README badge** | `/badge/<id>.svg` shows "verified", the date and the commit. |
| **Spinup Kit** | A zip with the verified Dockerfile, a GitHub Actions workflow that re-verifies on every push, a dev container, and setup notes. Built from facts of the run, not model-written. |
| **Python version matrix** | Rebuilds and re-verifies on Python 3.10 to 3.14 and shows which versions really work. |
| **Insights** | `/insights` aggregates real runs: tries until success and why runs failed. |
| **Live counters** | Runs, verified, fixed-after-a-failed-first-try, visitors, and "did this help" votes. Benchmark runs are labeled as such. |

## How it works

```mermaid
flowchart TD
  C[Clone repo] --> P[Plan Dockerfile and verify command]
  P --> B[docker build]
  B -->|fails| R[Read error and repair plan]
  B -->|ok| V[Run verify offline in sandbox]
  V -->|fails| R
  V -->|passes| OK[Verified: proof page, badge, kit]
  R -->|attempts left| P
  R -->|4 attempts used| F[Diagnose and categorize the failure]
```

```mermaid
flowchart LR
  U[Browser] --> N[nginx] --> A[FastAPI app]
  A -->|plan and repair| M[Model API]
  A -->|build and verify| D[Docker sandbox]
  A --> S[(stats.json and data/runs)]
```

### Design decisions

- **Verification is the ground truth.** A run only counts when the verify command exits 0 inside the sandbox.
- **Bounded retries.** At most 4 attempts; the repair prompt forbids returning the same Dockerfile.
- **Deterministic safety net.** If the verify command uses pytest and the Dockerfile does not install it, the server adds it.
- **No made-up files.** The kit, badge and proof pages come from recorded results, not model output.
- **Honest numbers.** Counters only count finished runs, and runs started by `bench.py` are labeled as benchmark runs.
- **Provider failover.** Gemini, Groq and Anthropic keys are tried in that order; every provider's error is reported if all fail.

## Quick start (Ubuntu)

```bash
sudo apt install -y docker.io git python3-venv
sudo usermod -aG docker $USER        # then log out and back in
git clone https://github.com/YOUR_USERNAME/spinup.git && cd spinup
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export GEMINI_API_KEY=your-key
export GEMINI_MODEL=gemini-3.5-flash-lite   # model names change, check your provider
uvicorn app:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY`, `GROQ_API_KEY`, `ANTHROPIC_API_KEY` | none | At least one is required. Tried in this order. |
| `GEMINI_MODEL` / `GROQ_MODEL` / `MODEL` | see `app.py` | Model for each provider. Set these to a current model name. |
| `MAX_TRIES` | 4 | Repair attempts per run |
| `BUILD_TIMEOUT` / `RUN_TIMEOUT` | 420 / 120 s | Limits for build and verify |
| `COOLDOWN` | 30 s | Per-IP wait between runs |
| `CONCURRENCY` | 1 | Simultaneous runs |
| `STATS_SALT` | `spinup` | Salt for hashing visitor IDs |

## Deploy on AWS

1. Launch Ubuntu 24.04 on EC2 (t3.medium or larger, 30 GB). Open ports 22 (your IP only) and 80.
2. Set instance metadata to IMDSv2 only with hop limit 1, and attach no IAM role.
3. `git clone` the repo on the server, then `bash deploy/setup.sh`. It installs Docker, nginx and a systemd service.
4. Put your keys in `/etc/spinup.env`, then `sudo systemctl restart spinup`.

## Benchmark

`bench.py` runs every URL in `repos.txt` through the live API and writes `results.md` and `results.json`.

```bash
python bench.py http://127.0.0.1:8000
```

Results from the deployed server:

[paste results.md here]

## API

| Endpoint | Purpose |
|---|---|
| `POST /api/runs` | Start a run `{repo_url}` |
| `GET /api/runs/{id}/events` | Server-sent event stream for a run |
| `GET /api/result/{id}` | Stored result JSON |
| `GET /badge/{id}.svg` | Verification badge |
| `GET /api/kit/{id}.zip` | Spinup Kit |
| `POST /api/matrix` | Start the Python version check |
| `GET /api/stats`, `GET /api/benchmark` | Live counters and benchmark data |
| `POST /api/visit`, `POST /api/feedback` | Visitor count and helpfulness vote |

Pages: `/` landing, `/app` tool, `/r/{id}` proof page, `/insights`.

## Project layout

```
app.py          FastAPI server and the agent loop
bench.py        Benchmark runner
static/         Landing page, app, proof page, insights, shared CSS, logo
deploy/setup.sh One-shot server setup (Docker, nginx, systemd)
```

## Security notes and limits

- Verification runs with no network, 1 GB RAM, 1 CPU, a 256-process cap and a 120 s limit.
- **The build step has network access** to install dependencies, so it runs untrusted repo code. Run it on a dedicated machine with no secrets, IMDSv2 hop limit 1 and no IAM role.
- Python projects only. Repos whose tests need the internet, a database, a GPU or secret keys will fail, and Spinup reports why.
- Passing in the sandbox does not guarantee a pass on every machine.
- The version matrix tests the repo's latest commit, which can differ from the original run.
- One run at a time, repos up to 100 MB, state kept in local JSON files (single server).
- No automated test suite yet.
- Small models can be weak at repair; results depend on the model you configure.

## Credits and disclosure

- Python libraries: FastAPI, Uvicorn, httpx.
- Infrastructure: Docker, nginx, systemd, Ubuntu.
- Model API: Google Gemini API (planning and repair), with Groq and Anthropic as optional fallbacks.
- Fonts: Bricolage Grotesque and JetBrains Mono via Google Fonts.
- All application code was written during the Dec 1 to Dec 7, 2026 sprint window, with AI assistance from Claude (Anthropic).
