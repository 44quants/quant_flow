# AGENTS.md — driving QuantFlow

QuantFlow orchestrates small, local AI agents ("quants") as UML-style
activity diagrams → runnable, schedulable, sandboxed flows.
Read `PLAN.md` first — it is the design contract.

## Stack

`uv` + Python 3.12, typer CLI, stdlib sqlite3, FastAPI (server — M3),
dependency-free vanilla JS canvas (M4). Command: `qflow`.

## Current state — milestone 1 (skeleton)

Working: spec parsing/validation (`qflow validate`), sequential execution
of `script` and `agent` nodes (`qflow run`), run records in
`~/.local/share/quantflow/qflow.db`, run workspaces in
`~/.local/share/quantflow/runs/<id>/` (logs + artifacts + status.json).

Not yet: fork/join parallel execution, VRAM budgeting, bwrap sandbox,
server/UI, scheduler, bash export.

```bash
uv run qflow doctor                    # dependency check
uv run qflow validate flows/hello.yaml
uv run qflow run flows/hello.yaml -v   # streams node logs
uv run qflow list ; uv run qflow runs
```

## Flow spec essentials

Nodes: `script` (shell `run:`) and `agent` (headless `opencode run --agent`).
`fork`/`join` + `branches:` parse and validate now; the M1 executor refuses
parallel flows politely. Edges wire node ids; `start`/`end` are virtual
terminals. Data passes through the shared run workspace — nodes get
`QFLOW_RUN_DIR`, `QFLOW_ARTIFACTS`, `QFLOW_NODE_ID` env vars and declare
`produces:` files collected into the run's artifacts dir. Per-node:
`timeout_min`, `on_fail: stop|continue`, `sandbox:` exceptions (schema
already; enforcement is M2).

## Conventions

- keep it dependency-free: new JS libs / ORMs / frameworks need a reason —
  the canvas is vanilla SVG by design (see PLAN.md tech stack).
- executor never silently swallows node failures — `on_fail` decides.
- verify: `uv run qflow validate <any .yaml you touched>` + a `hello` run.
