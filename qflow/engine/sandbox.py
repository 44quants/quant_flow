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
    env: [names]            env vars resolved from secrets.toml only
    show: [paths]           un-mask paths from the default hide-list
    open: true              escape hatch — run unsandboxed

Credential hide-list: sensitive paths are masked inside every sandbox —
dirs get a tmpfs overlay (empty), files get /dev/null — so even a
`net: full` node can't read ~/.ssh or the secrets store. Explicit
workdir/write/read binds (which come later in argv) win over masks;
`show:` skips a mask entirely.
"""
from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path
from typing import Any

from ..config import CONF_DIR
from ..spec import Node

# under the tmpfs /tmp — `/` itself is read-only, bwrap could not create it
SANDBOX_PREFIX = "/tmp/.qflow-tools"

# masked inside every sandbox — a flow with net:full + ro / could otherwise
# exfiltrate credentials. tmpfs mask for dirs, /dev/null mask for files.
HIDE_DIRS = (
    "~/.ssh", "~/.gnupg", "~/.aws", "~/.azure", "~/.kube", "~/.docker",
    "~/.password-store", "~/.local/share/keyrings",
    "~/.config/quantflow", "~/.config/devin", "~/.config/gh",
    "~/.config/opencode", "~/.config/hub",
    # opencode state may hold provider config — agents re-expose their own
    # dirs via rw binds (mounts below come later, so they win)
    "~/.cache/opencode", "~/.local/share/opencode", "~/.local/state/opencode",
)
HIDE_FILES = ("~/.netrc", "~/.git-credentials")


def available() -> bool:
    return shutil.which("bwrap") is not None


def _agent_rw_dirs() -> list[Path]:
    """opencode needs its own state dirs writable inside the sandbox."""
    home = Path.home()
    return [home / ".local/share/opencode", home / ".config/opencode",
            home / ".cache/opencode", home / ".local/state/opencode"]


_tools_dirs: dict[tuple[str, ...], Path] = {}


def build_tools_dir(tools: list[str]) -> Path | None:
    """A dir of symlinks to the allowed binaries (bound ro as the whole PATH).

    One dir per distinct tool set, reused across nodes and removed at exit.
    """
    found = {t: src for t in tools if (src := shutil.which(t))}
    if not found:
        return None
    key = tuple(sorted(found))
    td = _tools_dirs.get(key)
    if td is None or not td.is_dir():
        td = Path(tempfile.mkdtemp(prefix="qflow-tools-"))
        atexit.register(shutil.rmtree, td, ignore_errors=True)
        for t, src in found.items():
            (td / t).symlink_to(src)
        _tools_dirs[key] = td
    return td


def tool_names(node: Node) -> list[str]:
    """The node's PATH allowlist, launcher included. Empty = full host PATH."""
    tools = list(node.sandbox.get("tools", []) or [])
    launcher = "bash" if node.kind == "script" else "opencode"
    if tools and launcher not in tools:
        tools.append(launcher)
    return tools


def wrap(cmd: list[str], node: Node, run_dir: Path, env: dict[str, str], *,
         inline_env: bool = False,
         tools_dir: Path | None = None) -> tuple[list[str], dict[str, str], bool]:
    """Return (argv, env, sandboxed). Env is what the sandboxed process sees.

    The environment is handed over by exec, never through argv: `env:` secrets
    in `--setenv` would be world-readable in /proc/<pid>/cmdline. Only the bash
    exporter asks for `inline_env`, where values are `$NAME` references.
    """
    if node.sandbox.get("open") or not available():
        return cmd, env, False

    sb = node.sandbox
    resolved_net = sb.get("net") or ("full" if node.kind == "agent" else "none")
    cwd = node.workdir or str(run_dir)
    inside_env = dict(env)

    args: list[str] = [
        # absolute: `tools:` narrows PATH before bwrap itself is looked up
        "bwrap" if inline_env else (shutil.which("bwrap") or "bwrap"),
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

    # credential masks — applied before rw binds so explicit workdir/write
    # paths still win (later mounts override earlier ones)
    shown = {str(Path(p).expanduser()) for p in sb.get("show", []) or []}
    for d in (*HIDE_DIRS, str(CONF_DIR)):
        p = Path(d).expanduser()
        if p.exists() and str(p) not in shown:
            args += ["--tmpfs", str(p)]
    for f in HIDE_FILES:
        p = Path(f).expanduser()
        if p.exists() and str(p) not in shown:
            args += ["--ro-bind", "/dev/null", str(p)]

    rw_paths: list[str] = [str(run_dir)]
    if node.workdir:
        rw_paths.append(node.workdir)
    if node.kind == "agent":
        rw_paths += [str(p) for p in _agent_rw_dirs() if p.exists()]
    rw_paths += [str(Path(p).expanduser()) for p in sb.get("write", []) or []]
    for p in rw_paths:
        args += ["--bind", p, p]

    tools = tool_names(node)
    if tools:
        td = tools_dir or build_tools_dir(tools)
        if td:
            args += ["--ro-bind", str(td), SANDBOX_PREFIX]
            inside_env["PATH"] = SANDBOX_PREFIX

    if inline_env:
        args.append("--clearenv")
        for k, v in inside_env.items():
            args += ["--setenv", k, v]
    args += ["--chdir", cwd, "--"]
    return args + cmd, inside_env, True
