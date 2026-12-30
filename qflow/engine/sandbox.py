# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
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
`net: full` node can't read ~/.ssh or the secrets store. A workdir/write
bind of a hidden path itself, or of something in it, wins over the mask; a
bind of a folder above it doesn't: `workdir: ~` keeps ~/.ssh hidden.
`show:` skips a mask entirely.

/run is masked too. Its sockets are doors out of the sandbox: over the
session bus a step could have systemd start any command outside, and the ssh
agent signs for whoever asks. A read-only mount and `net: none` stop neither.

What this doesn't stop: with `net: full` a step reaches every service on
localhost, and what it writes in its workdir (git hooks, scripts) or, for an
agent, in opencode's own folders may be run later by you, outside.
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
    # other agents' logins and transcripts
    "~/.codex", "~/.claude/projects", "~/.local/share/devin",
    # tokens of the sibling apps, which can start programs as well
    "~/.config/quantsieve", "~/.config/quantfit", "~/.config/quantlab",
    "~/.config/quantarm", "~/.config/quantcoop", "~/.local/share/quantcoop",
    # browsers, mail and password managers
    "~/.mozilla", "~/.config/mozilla", "~/.config/google-chrome", "~/.config/chromium",
    "~/.config/BraveSoftware", "~/.config/vivaldi", "~/.config/microsoft-edge",
    "~/.thunderbird", "~/.config/Bitwarden", "~/.config/1Password", "~/.1password",
    "~/.config/op", "~/.local/share/kwalletd",
    # cloud tools
    "~/.config/gcloud", "~/.config/rclone", "~/.config/sops",
)
HIDE_FILES = (
    "~/.netrc", "~/.git-credentials", "~/.npmrc", "~/.pypirc",
    "~/.cargo/credentials.toml", "~/.claude.json", "~/.claude/.credentials.json",
    "~/.claude/history.jsonl", "~/.ollama/id_ed25519",
    "~/.bash_history", "~/.zsh_history", "~/.python_history",
)

# what programs need from /run although it is masked: name lookup (plain files,
# not the resolver's socket, which would answer even with `net: none`) and NixOS
RUN_KEEP = (
    "/run/systemd/resolve/stub-resolv.conf", "/run/systemd/resolve/resolv.conf",
    "/run/NetworkManager/resolv.conf", "/run/NetworkManager/no-stub-resolv.conf",
    "/run/resolvconf/resolv.conf",
    "/run/current-system", "/run/opengl-driver",
)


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

    # Mounts below /: a later one covers an earlier one, so they are applied from
    # the outermost folder inwards. At the same path the bind beats the mask.
    mounts: list[tuple[tuple[int, int], list[str]]] = []

    def mount(path: str, rank: int, *argv: str) -> None:
        real = Path(path)       # "$RUN_DIR" of an export isn't known yet: last
        depth = len(real.resolve().parts) if real.is_absolute() else 1000
        mounts.append(((depth, rank), list(argv)))

    shown = [Path(p).expanduser() for p in sb.get("show", []) or []]
    masks: list[Path] = []
    for d in ("/run", *HIDE_DIRS, str(CONF_DIR)):
        p = Path(d).expanduser()
        if p.exists() and p not in shown:
            masks.append(p.resolve())
            mount(str(p), 0, "--tmpfs", str(p.resolve()))
    for f in HIDE_FILES:
        p = Path(f).expanduser()
        if p.exists() and p not in shown:
            mount(str(p), 0, "--ro-bind", "/dev/null", str(p.resolve()))
    keep = [Path(p) for p in RUN_KEEP if Path("/run") not in shown]
    for p in (*keep, *shown):       # a shown path may lie inside a masked folder
        if any(p.resolve().is_relative_to(m) for m in masks):
            mount(str(p), 1, "--ro-bind-try", str(p), str(p))

    rw_paths: list[str] = [str(run_dir)]
    if node.workdir:
        rw_paths.append(node.workdir)
    if node.kind == "agent":
        rw_paths += [str(p) for p in _agent_rw_dirs() if p.exists()]
    rw_paths += [str(Path(p).expanduser()) for p in sb.get("write", []) or []]
    for p in rw_paths:
        mount(p, 2, "--bind", p, p)
    for _, argv in sorted(mounts, key=lambda m: m[0]):
        args += argv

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
