---
name: quantflow
description: Author, validate, install and run QuantFlow flows — YAML activity-diagram specs that orchestrate local AI agents (opencode "quants") and shell scripts on a single machine. Use when asked to create or edit a QuantFlow flow, build an agent pipeline, schedule agent work, or debug why a flow fails. Triggers: "write a flow", quantflow, qflow, agent pipeline, opencode orchestration, "automate X with agents".
---

# QuantFlow — flow authoring

QuantFlow runs flows = UML-style activity diagrams. Nodes are `script`
(bash) or `agent` (headless `opencode run --agent X --auto --model M`),
linked by edges, fan-out/in through `fork`/`join` bars. One store:
`~/.local/share/quantflow/flows/*.yaml` (or `flows_dir` from
`~/.config/quantflow/config.toml`) — flows are user data (personal
paths, scripts, secrets names); never save them inside the repo
(`flows/` is gitignored). Daemon `qflow serve` :8400 owns
ALL launching (trigger engine, run queue, notifier, kill-switch) — runs
are QUEUED single-lane (never overlap; GPU-serial).

Auth: the daemon requires `Authorization: Bearer $(cat
~/.config/quantflow/token)` on every endpoint (`qflow token` prints it;
`QFLOW_TOKEN` env works too). Only `/api/hooks` is exempt.

## The workflow — always

1. **Draft** the YAML (reference below), or start from a working one:
   `qflow templates`, then `qflow new <id> -t <template>`.
   To change an existing flow, prefer the edit commands over rewriting
   YAML; they keep the wiring right and refuse an edit that breaks the flow:
   `qflow tree <id>`, `qflow add <id> script name=x run='…' --after y`
   (`--before`, `--beside` = parallel), `qflow set <id> x run=@job.sh`,
   `qflow move|drop|copy|wire|unwire`, `qflow when`, `qflow notify`.
2. **Validate** before installing — never install unvalidated YAML:
   `qflow validate <file>` or `POST :8400/api/flows/validate {"yaml": "…"}`
   → `{ok, errors, warnings, problems}`; `problems` (and the CLI output)
   name the step and, where there is one, the exact fix.
   Try a single step with `qflow run <id> --step <name>`: it runs for real,
   on copies of the files earlier steps left when they last worked.
3. **Install**: `qflow install <file>` or `PUT :8400/api/flows/<id>` with
   `{"yaml": "…"}` or `{"flow": {<spec object>}}`. Both validate again.
4. **Run through the daemon**: `POST :8400/api/flows/<id>/run` → `run_id`
   (status starts `pending` — the queue is FIFO; `GET /api/runs` shows
   position; `POST /api/runs/<id>/cancel` drops it while pending,
   `/stop` kills it while running). Then poll `GET /api/runs/<id>`
   and `GET /api/runs/<id>/logs/<node>`.
   **Do not** use `qflow run` for real work — it executes in-process,
   skipping the queue, VRAM gate and kill-switch.

## Minimal flow

```yaml
id: mini-report            # slug [a-zA-Z][a-zA-Z0-9_-]*
name: Mini report          # display name (optional)
# vram_gb: 48              # GPU budget — omit for auto (nvidia-smi total); must be >0 if set
on_fail: stop              # default node failure policy
# schedule: "0 7 * * *"    # optional cron — daemon fires it
nodes:
  - id: gather
    kind: script
    run: |
      echo "data" > $QFLOW_RUN_DIR/data.txt
    workdir: /home/user/project
    produces: [data.txt]          # collected into runs/<id>/artifacts/gather/
  - id: summarize
    kind: agent
    agent: myagent                # .opencode/agents/myagent.md in workdir
    model: ollama/qwen3.8-256k:27b   # prefix REQUIRED; "" = agent default. Also
                                  # basalt/<name>, llama.cpp/<name>…: see `qflow models`
    workdir: /home/user/project
    prompt: "Read data.txt from the run dir and summarize it."
    timeout_min: 30               # 0/omitted = no cap; watchdog kills at deadline
    on_fail: continue             # absorb this node's failure, keep going
edges: [[gather, summarize]]
```

## Triggers & notifications (flow-level)

```yaml
triggers:                        # OR semantics — any fires a queued run
  - kind: cron; expr: "0 7 * * *"     # LOCAL time; shorthand: `- cron: "0 7 * * *"`
  - kind: file; glob: ~/out/*.jsonl; debounce_s: 30   # mtime watch
  - kind: flow; flow: upstream-id; status: completed  # run_done chaining
    pass_artifacts: true               # → QFLOW_TRIGGER_RUN_DIR
  - kind: webhook; name: deploy        # POST /api/hooks/<id>/deploy?key=…
  # every trigger: enabled: bool, cooldown_s: n
notify:                          # daemon-sent when the run ends
  on: [completed, failed]              # + aborted
  channels:
    - desktop                          # notify-send
    - webhook: https://ntfy.sh/topic   # or {type: webhook, url: …}
    - command: "bash notify.sh"        # gets QFLOW_* env; the run's files are in $QFLOW_RUN_DIR
    - type: smtp                       # daemon resolves creds
      to: me@x; host: smtp.x; user: q@x
      password_secret: SMTP_PASS       # a secrets.toml name
  # message: "{flow_name} → {status} ({error})"   # optional template
```

- `schedule: "<cron>"` still works — it folds into a cron trigger.
- Trigger payload lands in `status.json`/`trigger.json` and env:
  `QFLOW_TRIGGER_KIND|NAME|FLOW|RUN|RUN_DIR|JSON` — a downstream flow
  reads the upstream workspace via `QFLOW_TRIGGER_RUN_DIR`.
- `kind: notify` is an in-graph node for mid-flow pings
  (`channel: desktop|webhook|command`, `message:` templated).
- Trigger keys in spec are daemon-side only — `qflow export` notes them
  but bash export never fires them.

## Node spec

Common: `id` (required), `kind`, `run` (script), `workdir`, `agent`,
`model`, `prompt` (agent), `timeout_min`, `on_fail` (stop|continue),
`produces`, `note`, `sandbox`, `x`,`y` (canvas only — ignored by engine).
`notify` nodes take `channel`, `message`, `url` (webhook), `run` (command).

- `start`/`end` are virtual terminals — provide them implicitly; real
  `edges:` may reference `start`/`end` and they render as ● circles.
- `fork`/`join` bars: declare chains via `branches: [[n1,n2,…],[…]]` **or**
  fan-out `edges:` — not both. Chains in `branches` don't need `edges:`.
- `layout: {start: {x,y}, end: {x,y}}` — top-level key holding terminal
  positions; ignored by the engine.

## Semantics that bite (learned the hard way — respect these)

- **Duplicate YAML keys are rejected** at parse with the line number —
  hand-editing + UI saves used to create shadowed dups; now they error.
- **`on_fail`**: `stop` (default) fails the whole run; *inside a fork
  branch* it aborts only that chain — other chains continue. `continue`
  marks the node failed but proceeds. Use deliberately: `continue` on
  agents whose output is optional, `stop` on pipeline-critical steps.
- **`model`** is passed as `opencode run --model` and wins over agent
  frontmatter, project `opencode.jsonc`, and global config — it is NOT a
  hint. Empty/omitted `model:` = no flag → agent default chain applies.
- **Fork chains run serially** by default. `parallel: true` + declared
  `branches:` threads the chains — concurrent VRAM need = Σ branch peaks,
  gated at validate-time AND at run-time against actual free VRAM
  (`on_vram: fail|warn`). Parallel on an edge fan-out fork does nothing.
  Design for it only when the branches are small models or CPU work.
- **Sandbox is deny-by-default** (bwrap): ro filesystem (workdir + run
  dir rw), `net: none`, clean env, own PID ns, tmpfs /tmp. Agents get
  `net: full` implicitly. Open only what you need:
  ```yaml
  sandbox:
    net: full            # outbound network
    write: [/data/cache] # extra rw paths
    read: [/opt/data]    # extra ro paths
    env: [FTP_PASS]      # names only — values come from
                         # ~/.config/quantflow/secrets.toml, NEVER literals
                         # (NO daemon-env fallback — missing = warning)
    show: [~/.aws]       # un-mask a credential path hidden by default
    tools: [ffmpeg]      # required binaries (validated)
    open: true           # escape hatch — disable sandbox entirely
  ```
- **Credential hide-list**: `~/.ssh`, `~/.gnupg`, `~/.aws`,
  `~/.config/quantflow`, browsers and keyrings are tmpfs/`/dev/null`-masked
  inside the sandbox — even `net: full` nodes can't read them. `/run` is masked
  as well, so `systemctl`, `notify-send`, `docker` and the ssh agent don't work
  in a step: use a `notify` node, or open what the step needs with `show:`,
  e.g. `show: [/run/docker.sock]`.
- **`env:` + `net: full` on the same node = validator warning** — a
  secret plus a network is an exfiltration vector; expect the warning
  and either justify or split the node.
- **Workspace env**: `$QFLOW_RUN_DIR` (shared per run),
  `$QFLOW_ARTIFACTS`, `$QFLOW_NODE_ID`. Data between nodes goes through
  files on disk — there is no variable passing.
- **VRAM**: flow-level `vram_gb` budget vs `nvidia-smi`; `on_vram:
  fail|warn`. Agents should leave headroom — models load into VRAM.
- `x`/`y` positions are cosmetic; omit them and the UI auto-snakes a
  layout. Don't hand-tune unless asked.

## Small-model quant pattern: produce → gate (don't trust tool args)

Models ≤ ~11B (e.g. Bielik, llama3.1) frequently fail to serialize long
real content into `write`/`edit` tool arguments — they emit placeholders
(„Poprawiony tytuł"), `</tool_call>` fragments, or templates. Their
*chat* output is usually correct. When a quant must transform a file:

1. Persona: `read` input → print the whole corrected file **as the
   reply text** (deny `edit`/`write` entirely — write attempts waste
   budget and produce garbage anyway).
2. A following `script` node harvests the last contiguous block of
   payload lines from `$QFLOW_RUN_DIR/logs/<quant-node>.log`,
   validates hard (line count, strict parse, required keys, immutable
   fields byte-identical to the original), and only then replaces the
   file — worst case is *unchanged input*, never corruption.
3. Same node can add a deterministic fallback (direct `ollama
   /api/generate` per line, needs `sandbox.net: full`) so the
   correction still lands when the quant's output is unusable.

## Steps on Basalt, llama.cpp and other servers

`model: basalt/<name>` with a name from `qflow models`. "running" is used as it
is; "on demand" is started for the step (minutes for a big model) and stopped
when no later step needs it. So:

- put steps that share such a model next to each other: every switch between it
  and ollama loads a model again.
- parallel branches on different servers take turns; it won't be faster.
- loading time doesn't count towards `timeout_min`.
- another model on the same address, started by someone else, fails the step.
  It is never stopped for you.

## Verify a flow actually works

```bash
H="Authorization: Bearer $(cat ~/.config/quantflow/token)"
qflow validate <id|file>
curl -H "$H" localhost:8400/api/flows/<id>            # what the daemon will run
curl -H "$H" -X POST localhost:8400/api/flows/<id>/run
curl -H "$H" localhost:8400/api/runs/<rid>   # pending→running→completed/failed/aborted/cancelled
curl -H "$H" localhost:8400/api/runs/<rid>/logs/<node>
curl -H "$H" -X POST localhost:8400/api/runs/<rid>/stop    # running → aborted
curl -H "$H" -X POST localhost:8400/api/runs/<rid>/cancel  # pending → cancelled
```

What a flow costs to run: `qflow energy`, or `energy` on every run and
`gpu_wh`/`cpu_wh` per node in the API. Wh of graphics cards and processor, plus
what the user set for the rest of the PC.

`qflow export <id> -o run.sh` produces standalone bash — useful to review
exactly what will execute before running it live.

Porting a flow to another machine: the YAML carries no secrets, personas
or model blobs — `qflow doctor --flow <id|file>` reports exactly what the
host must provide (tools in script bodies, ollama models, secrets.toml
names, sandbox/workdir paths, trigger targets).
