"""System monitor — btop-style sampling for the run view.

GPUs (nvidia-smi), CPU (/proc/stat), RAM (/proc/meminfo), network
(/proc/net/dev), disk I/O (/proc/diskstats) — rate metrics need a previous
sample, kept in module state. Ollama resident models via /api/ps.
All Linux-native, no deps beyond httpx (already used).
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from typing import Any

import httpx

_prev: dict[str, Any] = {}


def _nvidia() -> list[dict]:
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=index,utilization.gpu,memory.used,memory.total,"
             "temperature.gpu,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return []
    except Exception:
        return []
    gpus = []
    for line in out.stdout.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 6:
            continue
        try:
            gpus.append({
                "index": int(p[0]), "util_pct": float(p[1]),
                "mem_used_gb": round(float(p[2]) / 1024, 1),
                "mem_total_gb": round(float(p[3]) / 1024, 1),
                "temp_c": float(p[4]), "power_w": float(p[5]),
            })
        except ValueError:
            continue
    return gpus


def _cpu() -> float | None:
    try:
        fields = open("/proc/stat").readline().split()[1:8]
        vals = [int(x) for x in fields]
        idle = vals[3] + vals[4]
        total = sum(vals)
        prev = _prev.get("cpu")
        _prev["cpu"] = (idle, total)
        if not prev:
            return None
        di, dt = idle - prev[0], total - prev[1]
        return round(100 * (1 - di / dt), 1) if dt else None
    except Exception:
        return None


def _mem() -> dict:
    out = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0])  # kB
    except Exception:
        return {}
    total = out.get("MemTotal", 0)
    avail = out.get("MemAvailable", 0)
    return {"total_gb": round(total / 2**20, 1),
            "used_gb": round((total - avail) / 2**20, 1)}


def _net() -> dict:
    try:
        rx = tx = 0
        for line in open("/proc/net/dev").readlines()[2:]:
            iface, rest = line.split(":", 1)
            if iface.strip() == "lo":
                continue
            cols = rest.split()
            rx += int(cols[0]); tx += int(cols[8])
        now = time.time()
        prev = _prev.get("net")
        _prev["net"] = (rx, tx, now)
        if not prev:
            return {}
        dt = now - prev[2] or 1
        return {"rx_kbs": round((rx - prev[0]) / 1024 / dt, 1),
                "tx_kbs": round((tx - prev[1]) / 1024 / dt, 1)}
    except Exception:
        return {}


_SKIP_DISK = re.compile(r"^(loop|ram|dm-|md|zram|sr|fd)")


def _disk() -> dict:
    try:
        rsec = wsec = 0
        for line in open("/proc/diskstats"):
            f = line.split()
            if len(f) < 14 or _SKIP_DISK.match(f[2]):
                continue
            rsec += int(f[5]); wsec += int(f[9])
        now = time.time()
        prev = _prev.get("disk")
        _prev["disk"] = (rsec, wsec, now)
        if not prev:
            return {}
        dt = now - prev[2] or 1
        return {"r_mbs": round((rsec - prev[0]) * 512 / 2**20 / dt, 2),
                "w_mbs": round((wsec - prev[1]) * 512 / 2**20 / dt, 2)}
    except Exception:
        return {}


def _ollama(url: str) -> list[dict]:
    try:
        r = httpx.get(f"{url}/api/ps", timeout=2.0)
        return [{"name": m["name"],
                 "vram_gb": round(m.get("size_vram", 0) / 2**30, 1),
                 "processor": m.get("processor", "")}
                for m in r.json().get("models", [])]
    except Exception:
        return []


_lock = threading.Lock()
_last: dict[str, Any] = {}
TTL = 1.0


def sample(ollama_url: str) -> dict:
    """Current reading. Rates are deltas against the previous sample, so
    concurrent callers share one instead of slicing each other's window."""
    global _last
    with _lock:
        if _last and time.time() - _last["ts"] < TTL:
            return _last
        _last = {
            "gpus": _nvidia(),
            "cpu_pct": _cpu(),
            "mem": _mem(),
            "net": _net(),
            "disk": _disk(),
            "ollama": _ollama(ollama_url),
            "ts": time.time(),
        }
        return _last
