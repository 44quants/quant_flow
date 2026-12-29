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
  The daemon owns ALL launching: trigger engine, run queue, notifier,
  webhook endpoint. Down = nothing fires.
- **Auth**: every endpoint needs `Authorization: Bearer <token>` — the
  token lives at `~/.config/quantflow/token` (auto-generated, `qflow token`
  prints it; `qflow token --rotate` invalidates & mints a new one —
  applies live, daemons re-read the file on change; `QFLOW_TOKEN` env
  override). Browsers log in at `/login` or via
  the `?token=` URL (sets the `qflow_token` cookie). `/api/hooks` uses
  per-hook keys.
- **Manifest**: `GET /api/agent` — endpoints + concepts in one JSON.
- **Flows**: YAML in the flows store — default
  `~/.local/share/quantflow/flows/`, overridable via `flows_dir` in
  `~/.config/quantflow/config.toml` (this machine:
  `/mnt/data/quant_flow/flows/`). **Flows are user data, not repo
  content** — they contain personal paths, scripts, secrets names and
  machine specifics; `flows/` is gitignored on purpose, never commit one.
  `PUT /api/flows/<id>` accepts `{yaml}` or `{flow: <spec object>}` —
  the canvas posts the latter.
- **Runs**: SQLite at `db_path` (default
  `~/.local/share/quantflow/qflow.db`; this machine:
  `/mnt/data/quant_flow/db/qflow.db`); workspaces at
  `runs_dir/<id>/{logs,artifacts,status.json,trigger.json}` (default
  `~/.local/share/quantflow/runs`; here `/mnt/data/quant_flow/runs`).
  `data_dir` moves the remaining UI state (`flow-order.json`).
  SSE stream
  `GET /api/events`. Runs are QUEUED — `POST …/run` returns a `pending`
  run_id that becomes `running` when the single lane frees.

## CLI

```bash
uv run qflow doctor                  # deps: bwrap, opencode, ollama, nvidia-smi
uv run qflow doctor --flow <id|file> # per-flow portability: tools/models/secrets/paths needed
uv run qflow list                    # flows in the store (same set as UI)
uv run qflow validate <id|file>      # accepts flow ids too
uv run qflow new / edit / install / rm  # flow write ops on the store
uv run qflow templates               # starter flows; `qflow new <id> -t <template>`
uv run qflow tree <id>               # outline: order, branches, files left last time
uv run qflow steps                   # ready-made steps (qflow/steps.yaml)
uv run qflow add <id> <step> [k=v…] [--after|--before|--beside X]   # wires itself in
uv run qflow set <id> [step] k=v…    # e.g. run=@job.sh sandbox.net=full; no step = the flow
uv run qflow move|drop|copy <id> <step> ; qflow wire|unwire <id> a b
uv run qflow when <id> --daily 07:00 | --file GLOB | --after FLOW | --webhook NAME | --remove N
uv run qflow notify <id> desktop --on failed
uv run qflow run <id> --step <name>  # one step, on the files earlier steps left
uv run qflow prune --days 30         # dry run; --yes deletes finished runs + workspaces
uv run qflow service show|install|uninstall   # systemd user unit
uv run qflow run <id|file> -v        # foreground, streams node logs
uv run qflow runs ; qflow show <id>  # history + per-node status/durations
uv run qflow logs <run> <node> -n 50 # past-run node logs (ANSI-stripped)
uv run qflow stop <run_id>           # kill a RUNNING run via daemon
uv run qflow cancel <run_id>         # drop a PENDING run from the queue
uv run qflow token                   # daemon auth token + login URL
uv run qflow triggers                # every trigger across flows + next fire
uv run qflow schedules ; qflow models ; qflow pull <model>   # models: ollama's and the servers'
uv run qflow energy [--price 1.15 --currency zł --rest 60 --psu 90]  # Wh and money per flow, last 30 days
uv run qflow export <id> -o f.sh     # standalone bash (parallel + bwrap inlined)
uv run qflow serve                   # daemon: engine + triggers + queue + UI :8400

NOTE: `qflow run` executes in-process — no daemon coordination (VRAM gate,
scheduler, kill-switch don't apply). Prefer the daemon for real work.
```

## API essentials

```bash
TOKEN=$(cat ~/.config/quantflow/token)    # or `qflow token`
H="Authorization: Bearer $TOKEN"
curl -H "$H" :8400/api/flows              # list (all flows in the store)
curl -H "$H" -X PUT :8400/api/flows/<id> -d '{"flow": {...}}'   # save (validates)
                                          # add "rev" (from GET) → 409 if it changed since
curl -H "$H" -X POST :8400/api/flows/edit -d '{"flow":{…},"op":{"op":"add","step":"fetch","at":{"after":"a"}}}'
                                          # → {flow, focus}; changes nothing on disk
curl -H "$H" -X POST :8400/api/flows/validate -d '{"flow":{…}}'  # + problems[{node,msg,fix}]
curl -H "$H" :8400/api/steps              # the step library
curl -H "$H" :8400/api/flows/<id>/files   # what each step left when it last worked
curl -H "$H" -X POST :8400/api/flows/<id>/run     # → {"run_id": ..., "position": n}
                                          # body {"step": "<name>"} runs just that one
curl -H "$H" :8400/api/runs | :8400/api/runs/<id> # status + per-node results
curl -H "$H" :8400/api/runs/<id>/logs/<node>?offset=0   # {lines, total}
curl -H "$H" :8400/api/runs/<id>/artifacts        # {files:[{path,size}]}; append /<path> to fetch one
curl -H "$H" :8400/api/templates                  # starter flows with their YAML
curl -H "$H" -X POST :8400/api/runs/<id>/stop     # running → aborted
curl -H "$H" -X POST :8400/api/runs/<id>/cancel   # pending → cancelled
curl -H "$H" :8400/api/triggers             # all triggers + next/last fire
curl -H "$H" -X POST :8400/api/triggers/fire -d '{"flow":"<id>","idx":0}'
curl -X POST ':8400/api/hooks/<flow>/<name>?key=<hook_key>' -d '{...}'  # no Bearer
curl -H "$H" ':8400/api/cron/preview?expr=0%207%20*%20*%20*'
curl -H "$H" :8400/api/models | :8400/api/vram | :8400/api/schedules
curl -H "$H" :8400/api/energy?days=30     # totals per flow; PUT {price_kwh, currency, rest_w, psu_pct}
curl -H "$H" :8400/api/secrets            # names only; PUT {name,value} write-once
curl -N -H "$H" :8400/api/events          # SSE: node_*/log/run_done/queue/trigger_fire
```

## Flow spec essentials

Node kinds: `script` (shell `run:`), `agent` (headless
`opencode run --agent X --auto --model M`), `notify` (mid-flow ping:
`channel: desktop|webhook|command`, `message:` supports `{flow} {run_id}
{node} {status} {trigger}`), `fork`/`join` (parallel bars;
declared `branches:` chains or edge fan-out), `start`/`end` virtual
terminals. `x`/`y` = canvas positions, ignored by the engine.

Flow-level `triggers:` — OR semantics, daemon-only; kinds
`cron{expr}`, `file{glob|globs|paths, debounce_s}`,
`flow{flow, status, pass_artifacts}`, `webhook{name}`; common
`enabled`, `cooldown_s`. `schedule:` = legacy alias for one cron trigger.
Fire payload → `status.json` + `trigger.json` + `QFLOW_TRIGGER_*` env
(KIND/NAME/FLOW/RUN/RUN_DIR/JSON).

Flow-level `notify:` — daemon-sent on run end:
`{on: [completed|failed|aborted], channels: [...], message: <template>}`;
channels `desktop`, `webhook: <url>` or `{type: webhook, url}`,
`command: <run>` / `{type: command, run}`, `{type: smtp, to, host, port,
user, password_secret}` (smtp password = secrets.toml name, daemon-side).

Execution is sequential by default. The one concurrency point: a fork
with declared `branches:` AND `parallel: true` runs its chains in
threads — sibling chains share the box, so concurrent VRAM need = Σ
branch peaks (design-time `validate_flow` checks it against the budget,
a runtime `free_gb` gate re-checks before the chains launch; `on_vram`
decides fail vs warn). A failing chain aborts only itself; the kill-
switch reaps every in-flight branch. Forks without `parallel` serialize
their chains; a fork without `branches:` (edge fan-out) is a marker —
its fan-out is ordered by the same topological walk and stays
sequential. Parallel forks are loud in the UI: ∥ badge + amber bar on
the node, `∥ parallel` chip on the flow card, `∥` log lines in the run.

Data passes through the shared run workspace: nodes get `QFLOW_RUN_DIR`,
`QFLOW_ARTIFACTS`, `QFLOW_NODE_ID` env vars; `produces:` files are collected
into `runs/<id>/artifacts/<node>/`.

Sandbox (bwrap, strict by default): ro filesystem except workdir + run dir,
`net: none` (agent nodes get `net: full`), clean env, own PID ns, tmpfs /tmp.
Per-node exceptions under `sandbox:`: `net: full`, `write: [paths]`,
`read: [paths]`, `env: [names]` (values from
`~/.config/quantflow/secrets.toml` ONLY — no daemon-env fallback),
`show: [paths]` (un-mask a hidden credential path), `tools: [names]`,
`open: true` (escape hatch). Credential dirs (`~/.ssh`, `~/.gnupg`,
`~/.aws`, `~/.config/quantflow`, keyrings) are tmpfs-masked inside the
sandbox — even `net: full` nodes can't read them. `env:` + `net: full`
on one node = validator warning (exfiltration vector).

Models: `model: <runtime>/<name>`; ollama is the default runtime, `basalt/`,
`llama.cpp/`, `vllm/`, `sglang/`, `server/` are model servers (`servers.py`):
`[[servers]]` in config.toml and in QuantSieve's (`servers_from`), or any that
is up. `Lane` starts one when a step needs it and stops it after the last such
step; it never stops one the run didn't start. Any other prefix is a provider
of opencode's own.

VRAM: flow `vram_gb` budget (omit = auto-detect via nvidia-smi; must be
>0 if set); fork
validation Σ branch peaks ≤ budget; runtime free-check before concurrent
levels; `on_vram: fail|warn`.

Triggers & queue: the daemon evaluates `triggers:` (15s tick; cron runs on
the machine's LOCAL time, DST-safe) and owns a
global FIFO run queue — runs never overlap (GPU safety). Non-manual
trigger fires dedup if the flow is already pending/running.
`/api/triggers` lists all + next_fire; `/api/schedules` = back-compat
cron view. Deployment for real machines: systemd user unit in
`deploy/qflow.service` + `loginctl enable-linger` (see README §Deployment).

## Conventions

- keep it dependency-free: new JS libs / ORMs / frameworks need a reason —
  the canvas is vanilla SVG by design (React Flow = named escape hatch,
  isolated behind the graph.js model/renderer split).
- front end: `ui.js` = kit (escaping, local time, palette, card art),
  `graph.js` = canvas model + renderer, `app.js` = views. Views are async:
  take `const stale = guard()` first and bail out after every await, or a
  slow view paints over the next one. `g.render()` rebuilds the SVG
  (coalesced per frame); pan/zoom only needs `g.renderView()`.
- **one set of edits**: whatever changes the shape of a flow is an op in
  `edit.py`; the canvas sends it to `/api/flows/edit`, the CLI
  (`cli_build.py`) applies it directly. Add new gestures there, never in JS,
  so both stay equal. `advice.py` finds likely mistakes; its fixes are ops.
- step runs (`trigger='step'`) fire no triggers or notifications and stay
  out of the flow's history; `engine/inputs.py` lends them earlier files.
- secrets reach nodes through the process environment, never argv — argv
  is world-readable in /proc and used to land in the logs.
- executor never silently swallows node failures — `on_fail` decides.
- **GPU etiquette**: don't launch flows containing `agent` nodes without
  checking VRAM use — QuantSieve runs own the GPUs when active; the engine
  reads `ollama ps` free-VRAM but cross-tool races are possible.
- verify: `uv run qflow validate <yaml>` + a `hello` run; canvas changes:
  `node --check qflow/web/*.js`. Backend changes: `uv run python
  tests/test_core.py`. Executor changes: `uv run python
  tests/test_parallel.py` (parallel-fork suite — timing, isolation,
  kill-switch, VRAM gate, barrier, spec warnings). Model servers, speed,
  energy: `uv run python tests/test_servers.py` (starts a pretend llama-server;
  `ollama` and `opencode` must stay stand-ins there, it unloads models).
- `qflow/web/apple-touch-icon.png` is GENERATED from `logo.svg` (Omarchy
  webapp icon auto-detect, served at `/static/`) — after changing the
  logo, regenerate: `rsvg-convert -w 512 -h 512 qflow/web/logo.svg |
  magick png:- -trim +repage -resize 240x240 -gravity center -background
  none -extent 256x256 qflow/web/apple-touch-icon.png`
- data flow rule: `/tmp` is tmpfs per node — nodes exchange data via
  `$QFLOW_RUN_DIR` + `produces:` → `runs/<id>/artifacts/<node>/`, never
  by sharing a workdir path.
- verified e2e: parallel opencode agents (gemma4 ∥ qwen3.8, files written
  via the write tool inside bwrap), secrets env injection + isolation,
  scheduler cron firing, VRAM runtime gate (refuses oversubscription),
  bash export incl. agent argv, UI drag/connect/save via selenium,
  model pull (qwen3.5:4b pulled → ran as agent), `GET /api/sys` +
  run-view monitor, same-flow dedup (409 on concurrent launch).
- `qflow/sysmon.py` samples nvidia-smi + /proc deltas + `runtimes.loaded` →
  `GET /api/sys`; the run view's bottom monitor strip polls it every 2s.
  `runtimes.py` only looks: which model servers run (ollama, Basalt,
  llama.cpp), what they hold, tok/s right now (two looks at `/slots`).
- `energy.py`: the DB keeps what was measured, GPU and CPU Wh; price, `rest_w`
  and `psu_pct` are applied when shown. The CPU's counter needs
  `deploy/60-cpu-power.rules` (root, once), else only the cards count.
- SSE events emitted through the queue are tagged `run_id` (incl.
  node_start/node_end/log/warn) — run views filter on it; without it a
  pending run's view absorbs a different run's node events. Global bus
  events (`queue`, `trigger_fire`, engine `warn`s) stay untagged.
- `defcon-fomo.yaml` in the flows store (currently
  `/mnt/data/quant_flow/flows/`, not the repo) is the faithful port of
  both bots' run.sh
  (sweep → agent → wait-obs → normalize → sweep → publish.sh → git
  commit ×2 as fork branches — chain failures isolate like the original).
  **NEVER run it without explicit user approval** — it pushes FTP and
  commits to two production repos.
- known-untested: real `defcon-fomo` run (production — ask first),
  iPad touch on a real device, small-model tool-call flakiness
  (llama3.1 serializes calls as text — persona must name the `write`
  tool explicitly; see quant-lab history).
