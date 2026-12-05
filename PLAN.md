# QuantFlow — plan

Visual orchestration for small, local AI agents ("quants"). Draw a UML-style
activity diagram on a canvas → it becomes a runnable, schedulable flow.
Same stack as QuantSieve: `uv` + FastAPI + SQLite + dependency-free vanilla JS
+ typer CLI. Command: `qflow`. Server: `qflow serve` → `127.0.0.1:8400`.

Grounded in prior art: `defcon` and `fomo` both run
`opencode run --agent X` headless → the agent writes `agent/out/obs.jsonl` →
deterministic scripts (normalize/publish/git) post-process → bash wraps it all
in locks, timeouts, kill-switches. `~/bin/run-defcon-fomo.sh` then sequences
whole systems. QuantFlow turns that bash discipline into a visual model.

## Core concepts

**Flow** — a declarative YAML spec (source of truth; git-friendly,
hand-editable, runnable headless). Stored in `~/.local/share/quantflow/flows/`,
validated by `qflow validate`, executed by the engine. Bash export is a
secondary artifact (`qflow export`), not the source of truth.

**Quant** — an agent node: headless `opencode run --agent <name>` in a
workdir, with a persona `.md`, a model tag, a prompt, a timeout, and declared
artifacts it produces. Plus **script nodes** for the deterministic glue
(normalize/publish/git — first-class citizens, not afterthoughts).

**Fork/join bars** — parallel regions expressed as explicit UML fork/join
nodes: a fork lists N branches (each a chain of node ids), the join waits for
all. The parallel set is visually obvious and exactly the unit VRAM validation
checks.

**Run** — one execution: record in SQLite + workspace at
`~/.local/share/quantflow/runs/<run_id>/` (artifacts, per-node logs, status).
SSE live progress like QuantSieve; watch a scheduled run execute on the iPad.

## Flow spec (v1)

```yaml
id: defcon-fomo            # unique; used by CLI/scheduler
name: DEFCON + FomoBot cycle
vram_gb: 48                # budget; default = auto-detect via nvidia-smi
schedule: "0 7,19 * * *"   # optional cron (daemon scheduler)
on_fail: continue          # run-level default; nodes may override

nodes:
  - id: defcon
    kind: script                          # wraps an existing system verbatim
    run: bash scripts/run.sh
    workdir: ~/projects/defcon
    timeout_min: 40
    on_fail: continue                     # don't block the rest (run-defcon semantic)

  - id: fomo-agent
    kind: agent
    workdir: ~/projects/fomo
    agent: fomo                           # .opencode/agents/fomo.md
    model: ollama/qwen3.8-256k:27b        # picker: local tags or registry pull
    prompt: "run one scan cycle"
    produces: [agent/out/obs.jsonl]
    timeout_min: 35

  - id: fan
    kind: fork
    branches:
      - [fomo-normalize, fomo-publish]
      - [backup-logs]

  - id: joined
    kind: join

  - id: fomo-normalize
    kind: script
    run: node scripts/normalize.js --no-git
    workdir: ~/projects/fomo
  - id: fomo-publish
    kind: script
    run: bash scripts/publish.sh
    workdir: ~/projects/fomo
    on_fail: continue
  - id: backup-logs
    kind: script
    run: rsync -a logs/ ~/backups/fomo/
    workdir: ~/projects/fomo

edges:
  - [start, defcon]
  - [defcon, fomo-agent]
  - [fomo-agent, fan]          # fork fans out to branch heads
  - [joined, end]              # branches' tails feed the join
start: [defcon]
end: [end]
```

Rules: nodes inside a branch chain sequentially and only connect within the
branch; the fork fans out to branch heads, branch tails feed the join.
`start`/`end` are implicit terminal nodes (drawn as UML circles).

## Execution engine

- Topological walk; on a fork, spawn one asyncio task per branch; join awaits
  all (`on_fail` governs whether a branch failure aborts the run or is logged
  and absorbed — mirrors run-defcon-fomo's "a failed first cycle does NOT
  block the second").
- `agent` node → `opencode run --agent <name> --auto` in `workdir` (reuses the
  workdir's `opencode.jsonc` for provider limits/compaction — the FomoBot
  lessons carry over for free). `script` node → subprocess with env:
  `QFLOW_RUN_ID`, `QFLOW_RUN_DIR`, `QFLOW_ARTIFACTS`, upstream `produces` paths.
- Run workspace `runs/<id>/`: `artifacts/` (declared outputs collected),
  `logs/<node>.log`, `status.json`. Workspace for files = the data-passing
  model — matches the obs.jsonl contract, debuggable after the fact.
- Per-node timeout (kills like `agentBudget.minutes + slack` today), stale-run
  sweep on startup, `--sweep`-style housekeeping, kill-switch via API/CLI.
- Serializes with itself; cross-tool GPU etiquette: reads the QuantSieve
  `run.lock` (and `ollama ps`) so a flow doesn't collide with a benchmark run.

## VRAM model

- Flow `vram_gb` budget; default auto-detect: sum of
  `nvidia-smi --query-gpu=memory.total` (2×3090 → 48 GB).
- Node footprint = ollama `/api/tags` blob `size` × configurable overhead
  factor (default 1.15 — KV cache + scratch; in `config.toml`).
- Design-time validation: for every fork, `Σ max(branch footprints) ≤ budget`
  (conservative worst case: each branch runs its largest model at the same
  moment). Validator says e.g. "three 7B quants fit, three 35B don't".
- Runtime preflight: before each parallel level, compare needed vs. actually
  free (`ollama ps` + nvidia-smi); wait/degrade/fail per `on_vram` policy.
- Daemon keeps a VRAM ledger: running nodes reserve footprints so two flows
  (or a schedule colliding with a manual run) can't oversubscribe.

## Scheduler

- Cron spec per flow, evaluated in `qflow serve` — one daemon owns runs, the
  VRAM ledger, and scheduling, so the UI always shows the truth. Runs list
  shows `next_fire`; missed fires (daemon down) are reported, not silently
  backfilled. Overlap policy per flow: `skip` (default) | `queue` | `allow`.

## Canvas / UI

Dependency-free vanilla JS + SVG (QuantSieve approach — no node_modules, no
build). UML activity-diagram visual language:

- nodes = rounded rects (agent = model-tinted, script = neutral),
  fork/join = thick bars, start/end = UML circles;
- touch-first: drag quants from a palette onto the canvas (Pointer Events,
  big hit targets, snap grid), tap two ports to connect, pinch/pan;
- palette: quants built from ollama tags (drag a model = new agent node),
  script node, fork/join bar, plus palette of saved snippets;
- right panel = node props (model picker with sizes + footprint estimate,
  prompt, timeout, on_fail, produces);
- fork bars show live ΣVRAM vs. budget — red when infeasible, before save;
- screens: **Flows** (list + editor), **Runs** (live SSE + history, like
  QuantSieve's Runs tab), **Schedule**.
- model picker data: `GET /api/models` proxies `ollama /api/tags`; "pull new"
  box searches the ollama registry and runs `ollama pull` (SSE progress).

## CLI

```
qflow serve                    # daemon: engine + scheduler + UI
qflow list                     # flows
qflow validate <file.yaml>
qflow run <id|file.yaml>       # foreground, streams node progress
qflow runs | qflow show <run>  # history, per-node status/logs
qflow stop <run>               # kill-switch
qflow export <id>              # best-effort standalone bash (locks, wait,
                               # timeouts inlined; daemon features absent)
qflow schedule <id> --cron "0 7 * * *" | --off
qflow models                   # ollama tags + footprint estimates
```

## API sketch

```
GET/POST /api/flows         GET/PUT /api/flows/<id>   POST /api/flows/validate
POST /api/flows/<id>/run    GET /api/runs   GET /api/runs/<id>  (+SSE /events)
POST /api/runs/<id>/stop
GET /api/models             POST /api/models/pull
GET /api/vram               # detected total, free now, ledger reservations
GET /api/agent              # machine-readable manifest (QuantSieve pattern)
```

## Repo layout

```
quant_flow/
  pyproject.toml            # uv; console script: qflow
  qflow/spec.py             # YAML flow schema + validation (incl. VRAM check)
  qflow/engine/             # executor, workspace, vram ledger, scheduler,
                           # opencode/subprocess runners, bash exporter
  qflow/db.py               # SQLite: flows mirror, runs, node_results
  qflow/server.py           # FastAPI REST + SSE + static UI
  qflow/cli.py              # typer CLI
  qflow/web/                # canvas SPA (vanilla JS + SVG)
  flows/                    # example flows (defcon-fomo as reference)
  AGENTS.md                 # how agents drive qflow via /api/agent
```

## Milestones

1. **Skeleton** — spec.py + `qflow validate` + `qflow run` executing
   sequential script/agent nodes; SQLite run records; run workspace.
2. **Fork/join engine** — asyncio branch tasks, join semantics, `on_fail`,
   timeouts, kill-switch; VRAM validator + ledger + runtime preflight.
3. **Server** — flows CRUD, runs + SSE, `/api/agent`, models/vram endpoints.
4. **Canvas v1** — palette, drag, tap-connect, props panel, save/validate;
   fork VRAM indicator.
5. **Scheduler** — cron in daemon, overlap policy, next_fire in UI.
6. **Bash export** + model registry pull; example `defcon-fomo` flow that
   reproduces run-defcon-fomo.sh (then decompose its internals into nodes).
7. **Polish** — touch refinements on iPad, dark Omarchy-consistent theme.

## Deferred (v2)

Decision diamonds/branching on data, sub-flow nodes, `llm` node kind (plain
ollama chat, no opencode), retries/backoff, secrets handling (ftp.txt-style),
artifact schema validation, cross-machine runners.
