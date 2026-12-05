"""Config — ~/.config/quantflow/config.toml + shared dirs."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path("~/.local/share/quantflow").expanduser()
FLOWS_DIR = DATA_DIR / "flows"
RUNS_DIR = DATA_DIR / "runs"
CONF_DIR = Path("~/.config/quantflow").expanduser()
DB_PATH = DATA_DIR / "qflow.db"
BUILTIN_FLOWS = Path(__file__).resolve().parent.parent / "flows"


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
    return cfg
