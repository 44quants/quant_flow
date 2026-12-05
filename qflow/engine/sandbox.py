"""Sandbox — bubblewrap wrapper for node execution.

Strict by default: read-only filesystem except the node's workdir + run
workspace, no network, clean env, own PID namespace, dies with parent,
hard timeout (enforced by the executor on the bwrap root process).

Everything else is a per-node `sandbox:` exception in the spec:
    net: full | none        agent nodes default to full (they need ollama);
                            script nodes default to none
    write: [paths]          extra rw mounts (workdir + run dir already rw)
    tools: [binaries]       PATH allowlist — dir of symlinks bound ro;
                            SOFT rail (absolute paths still resolve)
    env: [names]            env vars resolved from secrets.toml/os.environ
    open: true              escape hatch — run unsandboxed
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..spec import Node

SANDBOX_PREFIX = "/qflow-tools"


def available() -> bool:
    return shutil.which("bwrap") is not None


def _agent_rw_dirs() -> list[Path]:
    """opencode needs its own state dirs writable inside the sandbox."""
    home = Path.home()
    return [home / ".local/share/opencode", home / ".config/opencode",
            home / ".cache/opencode", home / ".local/state/opencode"]


def build_tools_dir(tools: list[str]) -> Path | None:
    """A dir of symlinks to the allowed binaries (bound ro as the whole PATH)."""
    td = Path(tempfile.mkdtemp(prefix="qflow-tools-"))
    ok = False
    for t in tools:
        src = shutil.which(t)
        if src:
            (td / t).symlink_to(src)
            ok = True
    return td if ok else None


def wrap(cmd: list[str], node: Node, run_dir: Path, env: dict[str, str]) -> tuple[list[str], dict[str, str], bool]:
    """Return (argv, env, sandboxed). Env is what the sandboxed process sees."""
    if node.sandbox.get("open") or not available():
        return cmd, env, False

    sb = node.sandbox
    resolved_net = sb.get("net") or ("full" if node.kind == "agent" else "none")
    cwd = node.workdir or str(run_dir)
    inside_env = dict(env)

    args: list[str] = [
        "bwrap",
        "--die-with-parent",
        "--unshare-pid",
        "--new-session",
        # whole host filesystem, read-only…
        "--ro-bind", "/", "/",
        # …then overlay the pieces that must be live
        "--proc", "/proc",
        "--dev", "/dev",            # minimal devtmpfs (no GPU devices)
        "--tmpfs", "/tmp",
    ]
    if resolved_net == "none":
        args.append("--unshare-net")

    rw_paths: list[str] = [str(run_dir)]
    if node.workdir:
        rw_paths.append(node.workdir)
    if node.kind == "agent":
        rw_paths += [str(p) for p in _agent_rw_dirs() if p.exists()]
    rw_paths += [str(Path(p).expanduser()) for p in sb.get("write", []) or []]
    for p in rw_paths:
        args += ["--bind", p, p]

    tools = list(sb.get("tools", []) or [])
    if tools:
        launcher = "bash" if node.kind == "script" else "opencode"
        if launcher not in tools:
            tools.append(launcher)
        td = build_tools_dir(tools)
        if td:
            args += ["--ro-bind", str(td), SANDBOX_PREFIX]
            inside_env["PATH"] = SANDBOX_PREFIX

    args += ["--clearenv"]
    for k, v in inside_env.items():
        args += ["--setenv", k, v]
    args += ["--chdir", cwd, "--"]
    return args + cmd, inside_env, True
