# AGENTS.md — driving QuantFlow

QuantFlow orchestrates small, local AI agents ("quants") as UML-style
activity diagrams → runnable, schedulable, sandboxed flows.
"Intelligence in small doses." Read `PLAN.md` — it is the design contract.

## Stack

`uv` + Python 3.12, typer CLI, stdlib sqlite3, FastAPI + uvicorn, croniter,
dependency-free vanilla JS + SVG canvas. Command: `qflow`. Daemon port: 8400.

Authoring flows? `skills/quantflow/SKILL.md` is the distilled playbook —
workflow, spec reference, and the semantics that bite.

## Orientation

- **Server**: `uv run qflow serve` → `http://127.0.0.1:8400` (UI + API).
- **Manifest**: `GET /api/agent` — endpoints + concepts in one JSON.
- **Flows**: YAML in `~/.local/share/quantflow/flows/` — the single store,
  generic per install. `PUT /api/flows/<id>` accepts `{yaml}` or
  `{flow: <spec object>}` — the canvas posts the latter.
- **Runs**: SQLite `~/.local/share/quantflow/qflow.db`; workspaces at
  `runs/<id>/{logs,artifacts,status.json}`; SSE stream `GET /api/events`.

## CLI

```bash
uv run qflow doctor                  # deps: bwrap, opencode, ollama, nvidia-smi
uv run qflow list                    # flows in the store (same set as UI)
uv run qflow validate <id|file>      # accepts flow ids too
uv run qflow new / edit / install / rm  # flow write ops on the store
uv run qflow run <id|file> -v        # foreground, streams node logs
uv run qflow runs ; qflow show <id>  # history + per-node status/durations
uv run qflow logs <run> <node> -n 50 # past-run node logs (ANSI-stripped)
uv run qflow stop <run_id>           # kill-switch via daemon (process-group TERM→KILL)
uv run qflow schedules ; qflow models ; qflow pull <model>
uv run qflow export <id> -o f.sh     # standalone bash (parallel + bwrap inlined)
uv run qflow serve                   # daemon: engine + scheduler + UI :8400

NOTE: `qflow run` executes in-process — no daemon coordination (VRAM gate,
scheduler, kill-switch don't apply). Prefer the daemon for real work.
```

## API essentials

```bash
curl :8400/api/flows                      # list (all flows in the store)
curl -X PUT :8400/api/flows/<id> -d '{"flow": {...}}'   # save (validates)
curl -X POST :8400/api/flows/<id>/run     # → {"run_id": ...}
curl :8400/api/runs | :8400/api/runs/<id> # status + per-node results
curl -X POST :8400/api/runs/<id>/stop
curl :8400/api/models | :8400/api/vram | :8400/api/schedules
curl -N :8400/api/events                  # SSE: node_start/node_end/log/run_done
```

## Flow spec essentials

Node kinds: `script` (shell `run:`), `agent` (headless
`opencode run --agent X --auto --model M`), `fork`/`join` (parallel bars;
declared `branches:` chains or edge fan-out), `start`/`end` virtual
terminals. `x`/`y` = canvas positions, ignored by the engine.

Execution is currently sequential: `parallel: true` on a fork is ignored
(the run logs a note) and fork `branches:` chains run one at a time —
everything serializes on the single GPU. A fork without `branches:` is a
marker — its edge fan-out is ordered by the same topological walk.

Data passes through the shared run workspace: nodes get `QFLOW_RUN_DIR`,
`QFLOW_ARTIFACTS`, `QFLOW_NODE_ID` env vars; `produces:` files are collected
into `runs/<id>/artifacts/<node>/`.

Sandbox (bwrap, strict by default): ro filesystem except workdir + run dir,
`net: none` (agent nodes get `net: full`), clean env, own PID ns, tmpfs /tmp.
Per-node exceptions under `sandbox:`: `net: full`, `write: [paths]`,
`read: [paths]`, `env: [names]` (values from
`~/.config/quantflow/secrets.toml`, never in YAML), `tools: [names]`,
`open: true` (escape hatch).

VRAM: flow `vram_gb` budget (omit = auto-detect via nvidia-smi; must be
>0 if set); fork
validation Σ branch peaks ≤ budget; runtime free-check before concurrent
levels; `on_vram: fail|warn`.

Scheduler: `schedule: "<cron>"` in the spec; daemon thread fires runs
(overlap = skip); `/api/schedules` shows next_fire.

## Conventions

- keep it dependency-free: new JS libs / ORMs / frameworks need a reason —
  the canvas is vanilla SVG by design (React Flow = named escape hatch,
  isolated behind the graph.js model/renderer split).
- executor never silently swallows node failures — `on_fail` decides.
- **GPU etiquette**: don't launch flows containing `agent` nodes without
  checking VRAM use — QuantSieve runs own the GPUs when active; the engine
  reads `ollama ps` free-VRAM but cross-tool races are possible.
- verify: `uv run qflow validate <yaml>` + a `hello` run; canvas changes:
  `node --check qflow/web/*.js`.
- data flow rule: `/tmp` is tmpfs per node — nodes exchange data via
  `$QFLOW_RUN_DIR` + `produces:` → `runs/<id>/artifacts/<node>/`, never
  by sharing a workdir path.
- verified e2e: parallel opencode agents (gemma4 ∥ qwen3.8, files written
  via the write tool inside bwrap), secrets env injection + isolation,
  scheduler cron firing, VRAM runtime gate (refuses oversubscription),
  bash export incl. agent argv, UI drag/connect/save via selenium,
  model pull (qwen3.5:4b pulled → ran as agent), `GET /api/sys` +
  run-view monitor, same-flow dedup (409 on concurrent launch).
- `qflow/sysmon.py` samples nvidia-smi + /proc deltas + `ollama ps` →
  `GET /api/sys`; the run view's bottom monitor strip polls it every 2s.
- `flows/defcon-fomo.yaml` is the faithful port of both bots' run.sh
  (sweep → agent → wait-obs → normalize → sweep → publish.sh → git
  commit ×2 as fork branches — chain failures isolate like the original).
  **NEVER run it without explicit user approval** — it pushes FTP and
  commits to two production repos.
- known-untested: real `defcon-fomo` run (production — ask first),
  iPad touch on a real device, small-model tool-call flakiness
  (llama3.1 serializes calls as text — persona must name the `write`
  tool explicitly; see quant-lab history).
