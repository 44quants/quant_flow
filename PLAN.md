# QuantFlow — plan

> **Intelligence in small doses.** Small, local AI agents ("quants") composed
> into flows — visual, schedulable, sandboxed.

Draw a UML-style activity diagram on a node-graph canvas → it becomes a
runnable, schedulable flow. Same stack as QuantSieve: `uv` + FastAPI + SQLite
+ dependency-free vanilla JS + typer CLI. Command: `qflow`. Server:
`qflow serve` → `127.0.0.1:8400`. Target platform: Linux (Omarchy/Arch first).

## Tech stack

| layer | choice | why |
|-------|--------|-----|
| backend | Python 3.12+ / `uv`, FastAPI + uvicorn, stdlib `sqlite3`, typer | QuantSieve-proven; SSE, REST, CLI share one codebase |
| specs | PyYAML + hand-rolled validator (`spec.py`) | git-friendly flows, same pattern as QuantSieve tests |
| scheduler | `croniter` (tiny dep) or vendored parser | cron semantics without writing a cron engine |
| agents | `opencode run --agent` headless, ollama HTTP API | existing toolchain; opencode.jsonc limits carry over |
| sandbox | `bubblewrap`, `nvidia-smi`, `ollama ps` | real kernel namespaces, not regexes |
| canvas | **vanilla JS + SVG + Pointer Events**, no build | <100 nodes, ~6 kinds; CSS styling free; touch via unified pointer events |
| canvas escape hatch | **React Flow** (Langflow/Flowise/n8n lineage) | only if vanilla editing proves janky — decided after M4, swap isolated to renderer |

Canvas architecture note: `graph model` (nodes/edges/viewport — pure data)
and `renderer` (SVG) stay separate modules from day one, so adopting React
Flow later means replacing the renderer, not the app. ComfyUI is a design
reference (it proves node-graphs are AI-native), not a dependency — it's a
whole application, not an embeddable library.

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
    sandbox:
      net: full                 # default: none — FTP upload needs it
      env: [FTP_PASS]           # resolved from secrets store at runtime
  - id: backup-logs
    kind: script
    run: rsync -a logs/ ~/backups/fomo/
    workdir: ~/projects/fomo
    sandbox:
      write: [~/backups]        # outside workdir — must be declared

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

## Safety model — strict by default

Nodes do real work — agents, scripts, git, OS tools — so the sandbox is a
first-class feature, not a lint. The honest boundary isn't pattern-matching
"dangerous commands"; it's constraining what a process can *touch*. On
Linux/Omarchy that's `bubblewrap` (unprivileged user namespaces — Flatpak's
tech, one `pacman` away; `qflow doctor` checks for it).

**Default profile** (every node, unless it opts out per-field):

| resource    | default |
|-------------|---------|
| filesystem  | read-only everywhere; rw only `workdir` + `runs/<id>/` |
| network     | `none` (`--unshare-net`) |
| environment | clean env; only `QFLOW_*` + declared `env:`/`secrets:` |
| processes   | own PID ns, `--die-with-parent`, kill-switch reaps the tree |
| time        | hard `timeout_min` → SIGTERM → SIGKILL |

**Per-node exceptions** in the spec — explicit, greppable, versionable:

```yaml
sandbox:
  net: full | none            # default none
  write: [~/backups/fomo]     # extra rw paths beyond workdir + run dir
  read: [/etc/ssl]            # extra ro paths (defaults already ro-bind /)
  tools: [bash, node, git]    # PATH allowlist — engine bind-mounts a dir of
                            # symlinks; SOFT rail (absolute paths bypass it)
  env: [FTP_HOST, FTP_PASS]   # names resolved from secrets store
  # open: true               # escape hatch — run unsandboxed, loudly flagged
```

- **Secrets**: `~/.config/quantflow/secrets.toml` (chmod 600) — names resolved
  at exec time; never in YAML, never in the run record, masked in logs.
  This replaces the `ftp.txt` pattern properly.
- **Agents are inside too**: opencode runs under the same bwrap profile; its
  own tool-permission prompts become a second, narrower layer.
- **Spec validator lints**: `rm -rf`, `sudo`, writes outside declared paths in
  `run:` strings → warnings unless silenced with an explicit `allow:` field.
- Honest limits: `tools:` is convenience, not a boundary (absolute paths
  bypass); `net: local` (ollama-only) needs a namespaced proxy → v2.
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

## Canvas / UI — Blender/Unreal nodes in UML grammar, with AI vibes

Dependency-free vanilla JS + SVG (QuantSieve approach — no node_modules, no
build). The interaction language of Blender shader nodes / Unreal Blueprints,
the semantics of a UML activity diagram, the finish of a modern AI tool
(ComfyUI is the proof this language is AI-native):

- **Canvas**: dark (Omarchy palette), subtle dot-grid that drifts with pan,
  gentle accent-mesh vignette; pinch zoom + two-finger pan on iPad, minimap
  bottom-right, zoom-to-fit.
- **Nodes**: rounded rects with a header band (kind glyph ⟩ agent / ≡ script
  / ▬ fork-join) and colored **socket ports** — in on the left, out on the
  right, Blender-style. Agent nodes carry a model-tinted accent border;
  script nodes neutral; fork/join drawn as thick UML bars spanning their
  lanes; start/end as UML circles.
- **Edges**: smooth cubic-bezier "noodles" with hover thicken; during a run
  they show animated flow dashes and the active node's aura pulses —
  data visibly moving through the diagram is the "AI vibe".
- **Interaction**: drag quants from a left palette drawer onto the canvas
  (Pointer Events — mouse + touch unified, ≥44px hit targets, snap grid),
  drag from socket to socket to connect (or tap-tap on touch), box-select,
  long-press context menu on iPad.
- **Palette**: quant chips built from ollama tags (dragging a model spawns
  an agent node), script, fork/join bar, saved snippets.
- **Props panel** (right): model picker with size + footprint estimate,
  prompt editor, timeout, on_fail, produces, sandbox toggles shown as
  visible exception chips — the strict profile is the default chip state.
- **VRAM meter**: top bar gauge of the flow's footprint vs. budget; fork
  bars tint red when their Σ exceeds budget — before you ever save.
- **Run view**: same canvas, live state overlay (SSE): node aura + spinner,
  green/red completion rings, tap a node → its log tail.
- Screens: **Flows** (list + editor), **Runs** (live + history, QuantSieve's
  Runs-tab pattern), **Schedule**, **Secrets** (names only — values
  write-once, never re-displayed).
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
qflow doctor                   # check deps: bwrap, opencode, ollama, nvidia-smi
qflow export <id>              # best-effort standalone bash (locks, wait,
                               # timeouts inlined; sandbox kept via bwrap if
                               # present, daemon features absent)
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

1. ✅ **Skeleton** — spec.py + `qflow validate` + `qflow run` executing
   sequential script/agent nodes; SQLite run records; run workspace.
   (Engine is level-based threads, not asyncio — see below.)
2. ✅ **Fork/join engine** — parallel branches as threads (topological
   levels), join semantics, `on_fail`, timeouts, kill-switch
   (process-group SIGTERM→SIGKILL); VRAM validator + free-check +
   `on_vram`. **bwrap sandbox**: strict default profile, per-node
   exceptions, secrets store, `qflow doctor`.
3. ✅ **Server** — flows CRUD+validate+run, runs + SSE, `/api/agent`,
   models/vram/schedules endpoints, static UI, run-stop kill-switch.
4. ✅ **Canvas v1** — palette (quant chips from ollama tags), drag,
   socket→socket bezier connect, props panel, save/validate via
   `PUT {flow}` → YAML, x/y persisted in spec, minimap, run view with
   live state coloring + log tails.
5. ✅ **Scheduler** — cron thread in daemon (`croniter`), overlap=skip,
   `next_fire` via `/api/schedules` + Schedule screen.
6. ✅ **Bash export** — `qflow export` standalone script (level-parallel
   `&`/`wait`, `timeout -k`, bwrap argv inlined; verified parallel).
   Model pull endpoint (`POST /api/models/pull`) written, untested.
   `flows/defcon-fomo.yaml` exists — real run pending GPU clearance.
7. **Polish** — touch refinements on iPad (unverified on device yet).

Deviations from original plan: threads+levels instead of asyncio;
fork VRAM tinting on canvas not implemented (meter shows global VRAM);
secrets store + scheduler + pull tested at API level only.

## Deferred (v2)

Decision diamonds/branching on data, sub-flow nodes, `llm` node kind (plain
ollama chat, no opencode), retries/backoff, `net: local` tier (ollama-only via
namespaced proxy), `confirm: true` nodes that pause for UI approval, artifact
schema validation, cross-machine runners, Wayland/GUI-tool support inside the
sandbox.
