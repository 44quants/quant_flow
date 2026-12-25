# QuantFlow

> **Intelligence in small doses** — small, local AI agents ("quants")
> composed into flows: visual, schedulable, sandboxed.

Draw a UML-style activity diagram on a node-graph canvas → it becomes a
runnable flow. Nodes are `script` (bash), `agent` (headless `opencode`),
or `notify`; everything runs sandboxed, one run at a time, launched by
triggers (cron / file-watch / flow-chaining / webhooks) or a button.

## Requirements

- Linux (Arch/Omarchy first), Python ≥ 3.12, [`uv`](https://docs.astral.sh/uv/)
- `ollama` + `opencode` for agent nodes, `bubblewrap` + `nvidia-smi` for
  sandbox/GPU gates — `qflow doctor` checks them all
- No GPU? Everything works except `agent` nodes — script flows are fine.

## Quick start — 5 minutes

```bash
git clone <repo> && cd quant_flow
uv sync                        # install deps into .venv
uv run qflow doctor            # sanity check — prints what's present/missing
uv run qflow serve             # start the daemon
```

On first start the daemon prints two lines:

```
QuantFlow → http://127.0.0.1:8400
login → http://127.0.0.1:8400/?token=0123abcd…
```

**Open the `login →` URL in your browser. You're in.** That's the whole
login story. (`qflow serve --open` does it for you.)

### The token — what you need to know

QuantFlow is a localhost-only server protected by a single token —
anyone with it can create and run flows, so treat it like a password.

- It lives at `~/.config/quantflow/token` (auto-generated, chmod 600,
  never committed). Lost it? `uv run qflow token` prints it + a fresh
  login URL.
- The browser stores it as a cookie after the first `?token=` login —
  you won't type it again.
- CLI commands (`qflow stop`, `qflow cancel`…) read the file
  automatically. Scripts/agents use
  `Authorization: Bearer $(cat ~/.config/quantflow/token)` or the
  `QFLOW_TOKEN` env var.
- Webhooks are the only exception — they use their own per-hook `?key=`.

### Your first flow

Fastest: **+ new flow**, pick a template, **▶ run**. Same thing in a shell:

```bash
uv run qflow templates                  # hello, kessel-run, night-watch, ask-a-quant
uv run qflow new my-flow -t kessel-run
uv run qflow run my-flow -v
```

From scratch: **+ new flow** → *Blank* → drag a `script` node from the left palette →
wire `● start` → node → `◎ end` → set `run: echo hello` → **save** → **▶ run**.

Want it to fire by itself? Click the **● start** circle — the trigger
editor opens. Pick `⏱ cron` → `daily at…` → set a time. Done — no cron
syntax needed. Click **◎ end** to add notifications ("ping me when it
finishes") — `desktop` pops a system notification, `webhook` POSTs to
ntfy.sh/Gotify, `smtp` sends real email.

Everything the UI does is plain YAML — this is the same flow:

```yaml
id: hello
name: Hello
triggers:
  - kind: cron
    expr: "0 7 * * *"     # daily at 07:00, this machine's local time
notify:
  on: [completed, failed]
  channels: [desktop]
nodes:
  - id: hi
    kind: script
    run: echo hello
```

Flows live in the store — `~/.local/share/quantflow/flows/` by default,
or `flows_dir` in `~/.config/quantflow/config.toml` if you point it
elsewhere — copy YAML in/out, that's it. Flows are user data: they carry
your paths, scripts and secrets names, so they stay out of the repo
(`flows/` is gitignored).

## Keeping it running (production)

`qflow serve` owns **everything**: triggers, the run queue,
notifications, the UI. If it's down, nothing fires — so run it under
systemd:

```bash
uv run qflow service show        # print the unit, change nothing
uv run qflow service install     # write it for this checkout, enable, start
loginctl enable-linger "$USER"   # REQUIRED — else it stops when you log out
journalctl --user -u qflow -f    # logs
```

(`deploy/qflow.service` is the same unit if you prefer to copy it by hand.)

`enable-linger` is the step everyone forgets: without it the daemon
dies at logout and overnight triggers silently never fire.

**Another machine**: `git clone && uv sync && uv run qflow doctor &&
uv run qflow serve`. Flows/secrets/token are per-machine
(`~/.local/share/quantflow/`, `~/.config/quantflow/`, or wherever
`XDG_DATA_HOME` / `XDG_CONFIG_HOME` point) — move flows by
copying YAML files or `PUT /api/flows/<id>`. To see what a flow needs
on a new host before running it: `qflow doctor --flow <id-or-path>` —
scans the spec and reports missing tools, models, secrets, paths,
triggers and notify channels.

## How launching works

- **Triggers** (flow-level `triggers:`, OR semantics):
  `cron`, `file` (glob watch), `flow` (fire when another flow's run
  finishes — chains pipelines), `webhook` (keyed POST URL).
- **Queue**: all launches go through a single FIFO lane — runs never
  overlap (GPU safety). Pending runs show in **Runs** with a position
  and a cancel button, and survive daemon restarts.
- **Notifications** (`notify:`): sent by the daemon when a run ends —
  `desktop`, `webhook`, `smtp`, `command`. `kind: notify` nodes ping
  mid-flow.

## Keyboard

`Ctrl K` jumps anywhere and runs any flow. `?` lists the rest: `g f` /
`g r` / `g t` switch views; in the editor `Ctrl S` saves, `Ctrl Z` undoes,
`L` tidies the layout, `F` fits it to the window.

## Troubleshooting

| symptom | fix |
|---|---|
| browser asks for a token | open the `login →` URL from `qflow serve` output, or `qflow token` |
| `401 unauthorized` (curl) | add `-H "Authorization: Bearer $(cat ~/.config/quantflow/token)"` |
| triggers don't fire | is the daemon up? `systemctl --user status qflow` / `journalctl --user -u qflow` |
| "address already in use" | a daemon is already running — `qflow` CLI talks to it; kill it or pick `--port` |
| agent nodes fail / VRAM | `qflow doctor`; something else may hold the GPU (`ollama ps`) |
| secrets | `~/.config/quantflow/secrets.toml` — flat `NAME = "value"` lines, chmod 600 (`deploy/secrets.toml.example`) |

CLI mirror: `qflow list|validate|run|runs|show|logs|stop|cancel|prune|
token|triggers|schedules|models|pull|export|new|templates|edit|install|rm|
service|doctor`. `Ctrl C` on a foreground `qflow run` is the kill-switch:
the node's process tree dies and the run is recorded as aborted.
Old runs pile up; `qflow prune --days 30` shows what would go, `--yes`
deletes it.
`qflow run` executes in-process (no queue/daemon coordination) — prefer
the daemon for real work.

## Agent skill — `skills/quantflow/`

`skills/quantflow/SKILL.md` teaches an agent to author, validate, install
and run flows: the validate→install→run workflow, the spec reference, and
the semantics that bite. Install:

```bash
ln -s /path/to/quant_flow/skills/quantflow ~/.agents/skills/quantflow   # Devin
ln -s /path/to/quant_flow/skills/quantflow ~/.claude/skills/quantflow   # Claude Code
# or: cp -r skills/quantflow ~/.agents/skills/quantflow
```

Agents that scan the repo need no install — `AGENTS.md` points at it,
and `GET /api/agent` is the machine-readable manifest.

## Layout

```
qflow/            engine (executor, triggers, notify, vram, sandbox), spec,
                  server (FastAPI + SSE + run queue + auth), CLI,
                  web/ (vanilla JS + SVG)
deploy/           systemd user unit for the daemon
skills/quantflow/ agent skill (flow authoring playbook)
AGENTS.md         driving QuantFlow headless — CLI/API reference
PLAN.md           design contract
```
