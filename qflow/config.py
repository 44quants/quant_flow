"""Config — ~/.config/quantflow/config.toml + shared dirs."""
from __future__ import annotations

import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path("~/.local/share/quantflow").expanduser()
FLOWS_DIR = DATA_DIR / "flows"
RUNS_DIR = DATA_DIR / "runs"
CONF_DIR = Path("~/.config/quantflow").expanduser()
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


def load() -> Config:
    cfg = Config()
    f = CONF_DIR / "config.toml"
    if f.exists():
        try:
            raw = tomllib.loads(f.read_text())
        except tomllib.TOMLDecodeError:
            return cfg
        cfg.ollama_url = raw.get("ollama_url", cfg.ollama_url)
        cfg.port = int(raw.get("port", cfg.port))
        cfg.vram_overhead = float(raw.get("vram_overhead", cfg.vram_overhead))
        if raw.get("flows_dir"):
            cfg.flows_dir = Path(raw["flows_dir"]).expanduser()
        if raw.get("db_path"):
            cfg.db_path = Path(raw["db_path"]).expanduser()
        if raw.get("runs_dir"):
            cfg.runs_dir = Path(raw["runs_dir"]).expanduser()
        if raw.get("data_dir"):
            cfg.home = Path(raw["data_dir"]).expanduser()
    return cfg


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
    conf_dir.mkdir(parents=True, exist_ok=True)
    t = secrets.token_hex(24)
    f.write_text(t + "\n")
    f.chmod(0o600)
    return t


def rotate_token(conf_dir: Path = CONF_DIR) -> str:
    """Generate a NEW token, replacing the old one (mode 600).

    Every session/cookie minted under the old token dies; a running
    daemon re-reads the file when it changes, so rotation applies on the
    next request — no restart needed.
    """
    conf_dir.mkdir(parents=True, exist_ok=True)
    f = conf_dir / "token"
    t = secrets.token_hex(24)
    f.write_text(t + "\n")
    f.chmod(0o600)
    return t
