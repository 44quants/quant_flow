# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Config — $XDG_CONFIG_HOME/quantflow/config.toml + shared dirs.

Defaults follow the XDG base-dir spec: config in ~/.config/quantflow, data
in ~/.local/share/quantflow. Every data path can be moved in config.toml.
"""
from __future__ import annotations

import os
import secrets
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path


def _xdg(var: str, default: str) -> Path:
    # the spec says relative values are invalid and must be ignored
    raw = os.environ.get(var, "")
    return Path(raw) if raw.startswith("/") else Path(default).expanduser()


DATA_DIR = _xdg("XDG_DATA_HOME", "~/.local/share") / "quantflow"
FLOWS_DIR = DATA_DIR / "flows"
RUNS_DIR = DATA_DIR / "runs"
CONF_DIR = _xdg("XDG_CONFIG_HOME", "~/.config") / "quantflow"
DB_PATH = DATA_DIR / "qflow.db"


@dataclass
class Config:
    home: Path = DATA_DIR
    flows_dir: Path = FLOWS_DIR
    runs_dir: Path = RUNS_DIR
    conf_dir: Path = CONF_DIR
    db_path: Path = DB_PATH
    ollama_url: str = "http://127.0.0.1:11434"
    port: int = 8400
    vram_overhead: float = 1.15
    # whose [[servers]] to use besides our own; None = nobody's
    servers_from: Path | None = None


def load() -> Config:
    cfg = Config(servers_from=CONF_DIR.parent / "quantsieve" / "config.toml")
    f = CONF_DIR / "config.toml"
    try:
        raw = tomllib.loads(f.read_text())
    except FileNotFoundError:
        return cfg
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as e:
        # falling back silently would point the daemon at the *default* store
        # and make the user's flows look deleted — say so
        print(f"qflow: ignoring {f}: {e}", file=sys.stderr)
        return cfg
    try:
        cfg.port = int(raw.get("port", cfg.port))
        cfg.vram_overhead = float(raw.get("vram_overhead", cfg.vram_overhead))
    except (TypeError, ValueError) as e:
        print(f"qflow: bad number in {f}: {e}", file=sys.stderr)
    cfg.ollama_url = str(raw.get("ollama_url", cfg.ollama_url)).rstrip("/")
    for key, attr in (("flows_dir", "flows_dir"), ("db_path", "db_path"),
                      ("runs_dir", "runs_dir"), ("data_dir", "home"),
                      ("servers_from", "servers_from")):
        if raw.get(key):
            setattr(cfg, attr, Path(str(raw[key])).expanduser())
    if raw.get("servers_from") in ("", False):
        cfg.servers_from = None
    return cfg


def write_private(f: Path, text: str) -> None:
    """Atomic write that is mode 600 from the first byte."""
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f".{f.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        tmp.replace(f)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def ensure_token(conf_dir: Path = CONF_DIR) -> str:
    """Daemon auth token — generated once, lives in conf dir (mode 600).

    Read it with `qflow token`; API clients send it as
    `Authorization: Bearer <token>` or the qflow_token cookie.
    """
    f = conf_dir / "token"
    try:
        t = f.read_text().strip()
        if t:
            if f.stat().st_mode & 0o077:
                f.chmod(0o600)
            return t
    except FileNotFoundError:
        pass
    return rotate_token(conf_dir)


def rotate_token(conf_dir: Path = CONF_DIR) -> str:
    """Generate a NEW token, replacing the old one (mode 600).

    Every session/cookie minted under the old token dies; a running
    daemon re-reads the file when it changes, so rotation applies on the
    next request — no restart needed.
    """
    t = secrets.token_hex(24)
    write_private(conf_dir / "token", t + "\n")
    return t
