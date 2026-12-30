# QuantFlow

> **Intelligence in small doses** — small, local AI agents ("quants")
> composed into flows: visual, schedulable, sandboxed.

![A flow at work: finished steps in green, a local model reading, its log and the graphics cards](docs/img/run.png)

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
git clone https://github.com/44quants/quant_flow.git && cd quant_flow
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

From scratch: **+ new flow** → *Blank*. Then build it step by step:

| you want to | on the canvas | in a shell |
|---|---|---|
| see what there is | | `qflow tree my-flow`, `qflow steps` |
| add the next step | **+ add step**, or `A` | `qflow add my-flow script run='date'` |
| put one in between | **+** on the wire | `qflow add my-flow fetch --after a` (or `--before b`) |
| do two things at once | **+ alongside**, or `B` | `qflow add my-flow script --beside a` |
| change a step | click it | `qflow set my-flow a run=@job.sh timeout_min=5` |
| try one step alone | **▶ try this step**, or `T` | `qflow run my-flow --step a` |
| use an earlier step's file | click its chip under the command | `$QFLOW_RUN_DIR/artifacts/<step>/<file>` |
| move or remove one | drag it onto a wire, `Del` | `qflow move my-flow a --after b`, `qflow drop my-flow a` |
| wire by hand | drag from a dot onto a step | `qflow wire my-flow a b`, `qflow unwire my-flow a b` |
| find what's wrong | the **!** on a step | `qflow validate my-flow` |
| start it by itself | **+ schedule** | `qflow when my-flow --daily 07:00` |
| hear about it | **+ notify me** | `qflow notify my-flow desktop --on failed` |

Steps are always wired in for you, and removing one closes the gap.
Trying a step really runs it, on copies of the files the steps before it
left the last time they worked; it doesn't notify anyone, start other flows
or count in the flow's history. Problems come with a fix: a button on the
canvas, the command to type in the shell.

Both ways edit the same YAML. An edit rewrites the file, so comments don't
survive it; if there were any, the old file stays next to it as `.bak`.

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

![The same flow in the editor](docs/img/editor.png)

*Two news bots in one flow: scripts collect the feeds, a local model reads them,
a second one proofreads, scripts publish the result.*

## What the sandbox stops, and what it doesn't

Each step runs in [bubblewrap](https://github.com/containers/bubblewrap). It can
read the system, but write only to its work folder and the run's folder. Scripts
have no network unless you allow it; agents have it, they need their model.
Logins, keys, browser profiles, QuantFlow's own token and the sockets of your
desktop session are hidden. A step opens what it needs, in its YAML:

```yaml
sandbox:
  net: full                    # network on
  write: [~/backups]           # one more folder to write to
  env: [FTP_PASS]              # a secret from secrets.toml, by name
  show: [/run/docker.sock]     # something hidden
```

It limits accidents and curious agents; it isn't a virtual machine:

- **Without `bwrap` installed, steps run unsandboxed.** `qflow doctor` says so.
- Other files in your home folder can be read. With `net: full` they can also be
  sent somewhere, and services on localhost can be reached.
- What a step writes in its work folder (scripts, git hooks), or an agent in
  opencode's folders, does harm if you run it later outside.
- `notify` steps, `notify: command` and model servers' start commands run
  outside, by design. So whoever can edit flows can run anything as you: run
  only flows you have read.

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

## Models beyond ollama

An agent step runs on ollama unless you choose otherwise. Under **runs on** in
the editor you can pick Basalt, llama.cpp, vLLM or SGLang; in YAML that is
`model: basalt/<name>` instead of `model: ollama/<name>`.

- A model server that is already up is used as it is, and left running.
- To let QuantFlow start one, describe it in `~/.config/quantflow/config.toml`:

  ```toml
  [[servers]]
  name   = "deepseek-v4.1-flash:1.75bit"
  engine = "basalt"                          # basalt | llama.cpp | vllm | sglang
  url    = "http://127.0.0.1:8080"
  start  = "deepseek-fast-basalt start"      # may return or stay in front
  stop   = "deepseek-fast-basalt stop"       # optional
  ```

  The step unloads ollama's models, starts the server, waits until it answers
  and stops it once no later step needs it. Its output is in the step's log.
- Entries in [QuantSieve](https://github.com/44quants/quant_sieve)'s config (`~/.config/quantsieve/config.toml`) are the
  same format and are used too. `servers_from = ""` in `config.toml` turns
  that off, another path reads another file.
- `qflow models` lists everything you can choose, with its state.
- **models in memory**, at the bottom of a run's page, shows what is loaded
  right now, whichever program runs it: its memory, what it is doing and how
  many tokens per second it does.

## What a run costs

While a run goes on, the daemon adds up what the graphics cards and the
processor use. **Runs** shows watt-hours per run and for the last 30 days; the run view
shows them live, and per step. Set a price there, or in a shell:

```bash
qflow energy --price 1.15 --currency zł --rest 60 --psu 90
qflow energy                            # totals per flow, last 30 days
```

The processor counts its own energy, but the kernel shows that to root only.
This opens it to the `wheel` group, once and for good; `qflow doctor` says
whether it worked:

```bash
sudo cp deploy/60-cpu-power.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo udevadm trigger --action=change --subsystem-match=powercap
```

Once is enough for QuantFlow, [QuantFit](https://github.com/44quants/quant_fit) and QuantSieve, and you must be in `wheel`
(`id` shows it). It asks for your password to copy the file; the password isn't
stored, and the apps never run as root. The counter is locked by default because
precise power readings can give away secrets of other programs (CVE-2020-8694);
members of `wheel` can become root anyway. To undo it:
`sudo rm /etc/udev/rules.d/60-cpu-power.rules`, then reboot.

Nothing inside a PC measures the rest. `--rest` adds a fixed number of watts for
board, memory, drives and fans while a run goes on, `--psu` the losses of a power
supply with that efficiency in percent. Together that is an estimate of what the
socket delivers; a socket meter gives you the real number to compare with.
Runs from before energy was measured show `—`.

## Keyboard

`Ctrl K` jumps anywhere and runs any flow. `?` lists the rest: `g f` /
`g r` / `g t` switch views; in the editor `A` adds the next step, `B` one
alongside, `T` tries the selected one, arrows walk between steps, `Enter`
edits, `Esc` goes back to the canvas, `Ctrl D` duplicates, `Del` removes,
`Ctrl S` saves, `Ctrl Z` undoes, `L` tidies, `F` fits it to the window.

## Troubleshooting

| symptom | fix |
|---|---|
| browser asks for a token | open the `login →` URL from `qflow serve` output, or `qflow token` |
| `401 unauthorized` (curl) | add `-H "Authorization: Bearer $(cat ~/.config/quantflow/token)"` |
| triggers don't fire | is the daemon up? `systemctl --user status qflow` / `journalctl --user -u qflow` |
| "address already in use" | a daemon is already running — `qflow` CLI talks to it; kill it or pick `--port` |
| agent nodes fail / VRAM | `qflow doctor`; something else may hold the GPU (`ollama ps`) |
| "clock cap failed" or similar from a model server | its start command wants a password; run it once in a terminal |
| secrets | `~/.config/quantflow/secrets.toml` — flat `NAME = "value"` lines, chmod 600 (`deploy/secrets.toml.example`) |

CLI mirror: `qflow list|validate|run|runs|show|logs|stop|cancel|prune|
token|triggers|schedules|models|pull|export|new|templates|edit|install|rm|
service|doctor|energy`, and for building `tree|steps|add|set|move|drop|copy|wire|
unwire|when|notify`. `Ctrl C` on a foreground `qflow run` is the kill-switch:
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

## Support

This is a personal project, and **support is best effort**: I read issues when I
have time, and can't promise answers, fixes or dates. For a problem with a flow,
the YAML, the step's log and the output of `qflow doctor` help most. Remove
tokens, webhook addresses and private paths first. Found a way out of the
sandbox? Please report it privately, with "Report a vulnerability" on the
Security page.

It is developed on Arch Linux with NVIDIA cards; other setups are less tested.

## License

Copyright (C) 2026 Krzysztof Suchcicki. QuantFlow is free software under the
[GNU AGPL, version 3 or later](LICENSE): you may use, change and share it. If you
pass on a modified version, or let others use one over a network, offer them its
source code under the same license. It comes without any warranty. QuantFlow isn't
affiliated with Ollama or opencode.

Part of [44quants](https://github.com/44quants).
