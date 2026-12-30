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

Grounded in prior art: two news bots, `defcon` and `fomo`, both run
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
schedule: "0 7,19 * * *"   # legacy alias → folds into a cron trigger
on_fail: continue          # run-level default; nodes may override

triggers:                  # what launches a run — OR semantics, daemon-only
  - kind: cron
    expr: "0 7,19 * * *"
  - kind: file
    glob: ~/fomo/agent/out/*.jsonl   # mtime watch, polled
    debounce_s: 30
  - kind: flow
    flow: sweep-source                   # fires when that flow's run ends
    status: completed                    # completed|failed|aborted|*
    pass_artifacts: true                 # injects QFLOW_TRIGGER_RUN_DIR
  - kind: webhook
    name: deploy                         # POST /api/hooks/<id>/deploy?key=…
  # common fields on every trigger: enabled: bool, cooldown_s: n

notify:                    # run-lifecycle notifications — daemon dispatches
  on: [completed, failed]                # + aborted
  channels:
    - desktop                            # notify-send
    - webhook: https://ntfy.sh/qflow
    - command: "bash notify.sh"          # gets QFLOW_* env
    - smtp: {to: me@x, host: smtp.x, user: q@x, password_secret: SMTP_PASS}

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

## Model servers besides ollama

- `model: <runtime>/<name>`, runtime = ollama (default), basalt, llama.cpp,
  vllm, sglang, server. Other prefixes are opencode's own providers and pass
  through untouched.
- Such a server holds one model from start to end and usually fills the GPUs,
  so a run has one **lane**: it unloads ollama, starts the server, keeps it
  while a later step wants it, and stops it. Parallel branches that want
  different servers take turns. A server the run didn't start is never stopped;
  if one is in the way, the step fails and says so.
- A daemon that dies leaves `runs_dir/started-server.json`; the next one stops
  what it names, after checking pid and birth time.
- opencode learns about the server through `OPENCODE_CONFIG_CONTENT` in the
  node's environment. The user's opencode.json is never written.

## Energy

- Measured and stored: `runs.gpu_wh`, `runs.gpu_w_max`, `runs.cpu_wh`, and
  `gpu_wh`/`cpu_wh` per node. Parallel steps share a reading; the cards' goes
  to agents first. The processor's counter (RAPL) is root-only until
  `deploy/60-cpu-power.rules` is installed; `cpu_wh` stays NULL without it.
- Everything else is worked out when shown, so a change applies to old runs
  too: money, board/memory/drives/fans (`rest_w`), power supply losses
  (`psu_pct`). Settings: `<data_dir>/energy.json`.

## Triggers, queue & notifications

**One daemon owns launches.** `qflow serve` runs the trigger engine, the run
queue, the notifier, and the webhook endpoint — if it's down, nothing fires
(missed cron fires are missed, not backfilled; webhooks get conn-refused).
Deployment = a systemd user service + `loginctl enable-linger` (see README).

**Trigger engine** (`engine/triggers.py`, 15 s tick): cron via `croniter`;
file-watch via polled mtime signatures with `debounce_s` (no inotify dep);
flow-events via the daemon `Bus` `run_done` stream — chaining QuantSieve→
QuantFlow-style pipelines and failure→cleanup flows is free; webhooks via
`POST /api/hooks/<flow>/<name>?key=<hook_key>` (per-hook generated key in
`hooks.json` — an unprotected hook is a launch vector). Fires dedup against
the queue, `cooldown_s` per trigger, payload lands in `status.json`,
`trigger.json`, and `QFLOW_TRIGGER_*` env (`KIND`, `NAME`, `FLOW`, `RUN`,
`RUN_DIR` — `pass_artifacts` hands the downstream flow the upstream
workspace).

**Run queue** — single-lane FIFO (`RunQueue` in server.py): every launch
path (UI, API, cron, file, flow, webhook) calls `enqueue()` → run row starts
as `pending` and one dispatcher thread executes it. GPU-serial, same
discipline as nodes inside a flow. Pending rows persist in SQLite and
re-enqueue on daemon restart; non-manual triggers merge instead of stacking
a duplicate; ~64 pending cap; `POST /api/runs/<id>/cancel` drops a queued
run (`stop` stays for running). `qflow run` stays the in-process bypass.

**Notifications** (`engine/notify.py`): flow-level `notify:` is dispatched
by the daemon on `run_done` — covers UI/API/trigger/manual launches alike.
Channels: `desktop` (notify-send), `webhook` (ntfy/Gotify/Discord/Slack —
stdlib urllib), `command` (arbitrary script + QFLOW_* env), `smtp` (stdlib
smtplib; `password_secret` resolved from secrets.toml by the daemon — never
enters node env). `kind: notify` is a real in-graph node for mid-flow pings
(desktop/webhook/command — smtp stays flow-level).

## Daemon auth & secret hygiene

- Single token at `~/.config/quantflow/token` (chmod 600, generated on
  first serve; `qflow token` prints it + a login URL). All API endpoints
  require `Authorization: Bearer` (CLI auto-reads the file; `QFLOW_TOKEN`
  env override) or the HttpOnly SameSite=Strict cookie set by
  `POST /api/login`. `/api/hooks` is exempt (per-hook keys instead).
  Host/Origin must be localhost — kills DNS-rebinding and browser
  drive-by POSTs against 127.0.0.1. Never binds anything but 127.0.0.1.
- The real boundary is *who can author/save flows* — the sandbox cannot
  make `net: full` safe, so writing a flow is a privileged act (token).
- `sandbox.env` resolves **from secrets.toml only** — no daemon-env
  fallback (a flow can't name arbitrary vars in the daemon's env).
- `/run` is masked in the sandbox: the session bus, the ssh agent and Docker's
  socket would each let a step act outside of it.
- Sandbox hide-list: `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.config/quantflow`
  (secrets.toml + token), keyrings get tmpfs/`/dev/null` masks inside bwrap
  — even `net: full` nodes can't read them. `sandbox.show:` un-masks a path.
- Validator warns on `env:` secrets + `net: full` on the same node
  (exfiltration vector); UI shows ⚠ safety badges on such flows.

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
- **Building**: "+" on every wire, "+ alongside" on every step, one step
  picker (`steps.yaml`) behind every gesture; steps wire, name and place
  themselves. All edits live in `edit.py`, shared with the CLI. A step can be
  tried alone; problems sit on the step they belong to, with a fix.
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
qflow validate <id|file.yaml>  # problems per step, each with the fixing command
qflow run <id|file.yaml>       # foreground, streams node progress; --step <name>
qflow tree|steps|add|set|move|drop|copy|wire|unwire|when|notify   # build a flow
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
POST /api/login {token}     GET /api/me         # auth: Bearer everywhere else
GET/POST /api/flows         GET/PUT /api/flows/<id>   POST /api/flows/validate
POST /api/flows/<id>/run    GET /api/runs   GET /api/runs/<id>  (+SSE /events)
POST /api/runs/<id>/stop    POST /api/runs/<id>/cancel   # stop running / drop pending
GET /api/triggers           POST /api/triggers/fire {flow, idx}
POST /api/hooks/<flow>/<name>?key=…             # webhook trigger entry
GET /api/cron/preview?expr=… GET /api/schedules # back-compat cron view
GET/PUT /api/secrets        # names only / write-once values
GET /api/models             POST /api/models/pull   # ollama's and the servers'
GET /api/energy?days=30     PUT /api/energy {price_kwh, currency, rest_w, psu_pct}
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
  qflow/templates/          # example flows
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
7. **Polish** — touch refinements on iPad (unverified on device yet).
8. ✅ **Events & notifications** — `triggers:` spec (cron/file/flow/webhook
   + `schedule:` alias), single-lane FIFO run queue (pending→running→done,
   persisted + restart restore, cancel), daemon token auth + login page +
   Host/Origin guards, secrets-only env resolution + credential hide-list +
   `show:` + env×net warnings + safety badges, `notify:` lifecycle channels
   (desktop/webhook/smtp/command) + `kind: notify` node, Triggers screen +
   terminal chips/editors, `/api/hooks` keyed webhooks, `qflow
   token/cancel/triggers`, systemd deployment story.

Deviations from original plan: threads+levels instead of asyncio;
fork VRAM tinting on canvas not implemented (meter shows global VRAM);
secrets store + scheduler + pull tested at API level only.

## Deferred (v2)

Decision diamonds/branching on data, sub-flow nodes, `llm` node kind (plain
ollama chat, no opencode), retries/backoff, `net: local` tier (ollama-only via
namespaced proxy), `confirm: true` nodes that pause for UI approval, artifact
schema validation, cross-machine runners, Wayland/GUI-tool support inside the
sandbox.
