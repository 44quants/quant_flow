# QuantFlow

> **Intelligence in small doses** — small, local AI agents ("quants")
> composed into flows: visual, schedulable, sandboxed.

Draw a UML-style activity diagram on a node-graph canvas → it becomes a
runnable, schedulable flow. Nodes are `script` (bash) or `agent`
(headless `opencode`), fanned out/in through `fork`/`join` bars, gated by
VRAM budget and a bwrap sandbox. See `PLAN.md` for the design contract
and `AGENTS.md` for agent-oriented driving.

## Requirements

- Linux (Arch/Omarchy first), Python ≥ 3.12, [`uv`](https://docs.astral.sh/uv/)
- `ollama` + `opencode` for agent nodes, `bubblewrap` + `nvidia-smi` for
  sandbox/GPU gates — `qflow doctor` checks them all

## Install & run

```bash
git clone <repo> && cd quant_flow
uv run qflow doctor        # dependency check
uv run qflow serve         # daemon → http://127.0.0.1:8400
```

Open the UI, draw or `+ new flow`, `▶ run`. Flows live in
`~/.local/share/quantflow/flows/` — one generic store, nothing ships
preinstalled. CLI mirrors the API: `qflow list|validate|run|runs|show|logs|
stop|schedules|models|pull|export|new|edit|install|rm`.

## Agent skill — `skills/quantflow/`

`skills/quantflow/SKILL.md` teaches an agent to author, validate, install
and run flows: the validate→install→run workflow, the spec reference, and
the semantics that bite (fork branches vs edges, `on_fail` isolation,
sandbox deny-defaults, secrets handling).

Install it into your agent's skills directory — symlink keeps it synced
with the repo:

```bash
# agents that read ~/.agents/skills (e.g. Devin)
ln -s /path/to/quant_flow/skills/quantflow ~/.agents/skills/quantflow

# Claude Code — global
ln -s /path/to/quant_flow/skills/quantflow ~/.claude/skills/quantflow

# or copy instead of linking if your agent doesn't follow symlinks
cp -r skills/quantflow ~/.agents/skills/quantflow
```

Agents that scan the repo directly (OpenCode, Cursor, plain `cat`) need
no install — `AGENTS.md` points at the skill.

## Layout

```
qflow/            engine (executor, scheduler, vram, sandbox), spec,
                  server (FastAPI + SSE), CLI, web/ (vanilla JS + SVG)
skills/quantflow/ agent skill (flow authoring playbook)
AGENTS.md         driving QuantFlow headless — CLI/API reference
PLAN.md           design contract
```
