# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""VRAM model — detection, footprints, fork-budget validation.

Total: nvidia-smi sum. Node footprint: ollama /api/tags blob size × overhead
(default 1.15 for KV cache + scratch). A fork's worst case is Σ of each
branch's peak node — all branches are live at the same moment.
"""
from __future__ import annotations

import subprocess
from typing import Any

import httpx

from ..servers import split
from ..spec import Flow

DEFAULT_OVERHEAD = 1.15


def detect_gb() -> tuple[float, float] | None:
    """(total, used) VRAM in GiB per nvidia-smi, all GPUs summed."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        rows = [[int(v) for v in line.split(",")]
                for line in out.stdout.strip().splitlines()]
    except Exception:
        return None
    if out.returncode != 0 or not rows:
        return None
    return sum(r[0] for r in rows) / 1024, sum(r[1] for r in rows) / 1024


def detect_total_gb() -> float | None:
    gb = detect_gb()
    return gb[0] if gb else None


def model_sizes(ollama_url: str) -> dict[str, float]:
    """ollama tag name → blob size in GiB."""
    try:
        r = httpx.get(f"{ollama_url.rstrip('/')}/api/tags", timeout=10)
        r.raise_for_status()
        return {m["name"]: m["size"] / 1024**3 for m in r.json().get("models", [])}
    except Exception:
        return {}


def used_gb(ollama_url: str) -> float | None:
    """VRAM currently held by loaded ollama models (/api/ps)."""
    try:
        r = httpx.get(f"{ollama_url.rstrip('/')}/api/ps", timeout=10)
        r.raise_for_status()
        return sum(m.get("size_vram", 0) for m in r.json().get("models", [])) / 1024**3
    except Exception:
        return None


def norm_model(model: str) -> str:
    """'ollama/qwen3.8:27b' → 'qwen3.8:27b'."""
    return model.split("/", 1)[1] if model.startswith("ollama/") else model


def node_footprint_gb(model: str, sizes: dict[str, float],
                      overhead: float = DEFAULT_OVERHEAD) -> float | None:
    tag = norm_model(model)
    if tag in sizes:
        return sizes[tag] * overhead
    # tags sometimes listed without the library prefix or with :latest implicit
    if ":" not in tag and f"{tag}:latest" in sizes:
        return sizes[f"{tag}:latest"] * overhead
    return None


def validate_flow(flow: Flow, sizes: dict[str, float],
                  overhead: float = DEFAULT_OVERHEAD) -> tuple[list[str], list[str]]:
    """Design-time VRAM check. Returns (errors, warnings).

    Budget = flow.vram_gb, else detected total. Per fork: Σ of each branch's
    peak footprint must fit. Also: largest single node must fit.
    """
    errors: list[str] = []
    warnings: list[str] = []
    budget = flow.vram_gb or detect_total_gb()
    if budget is None:
        if any(n.kind == "agent" for n in flow.nodes.values()):
            warnings.append("no vram_gb and GPU total undetectable — skipping VRAM validation")
        return errors, warnings

    def fp(node_id: str) -> float:
        n = flow.nodes[node_id]
        if n.kind != "agent" or not n.model or served(n.model):
            return 0.0
        v = node_footprint_gb(n.model, sizes, overhead)
        if v is None:
            warnings.append(f"{n.id}: model '{n.model}' not in ollama — footprint unknown")
            return 0.0
        return v

    # largest single node must fit
    peak = max((fp(n.id) for n in flow.nodes.values()), default=0.0)
    if peak > budget:
        errors.append(f"largest agent needs {peak:.1f} GB — exceeds budget {budget:.1f} GB")

    # every fork's concurrent set must fit
    for n in flow.nodes.values():
        if n.kind != "fork":
            continue
        chains = flow.resolve_branches(n)
        used = {flow.nodes[b].model for c in chains for b in c
                if flow.nodes[b].kind == "agent" and flow.nodes[b].model}
        if n.parallel and len(used) > 1 and any(map(served, used)):
            warnings.append(f"fork '{n.id}': {', '.join(sorted(used))} can't share the GPUs — "
                            "its agents take turns instead of running at the same time")
        per_branch = [max((fp(b) for b in chain), default=0.0) for chain in chains]
        need = sum(per_branch) if n.parallel else max(per_branch, default=0.0)
        if need > budget:
            errors.append(
                f"fork '{n.id}' needs {need:.1f} GB across {len(chains)} branches "
                f"(peaks: {', '.join(f'{p:.1f}' for p in per_branch)}) — "
                f"exceeds budget {budget:.1f} GB")
    return errors, warnings


def served(model: str) -> bool:
    """On a server that manages its own memory (Basalt, llama.cpp, …). Such a
    step gets the GPUs to itself, so it never adds up with others."""
    return split(model)[0] not in ("", "ollama")


def fork_need_gb(flow: Flow, fork_id: str, sizes: dict[str, float],
                 overhead: float = DEFAULT_OVERHEAD) -> float:
    """Worst-case concurrent footprint of a fork: Σ per-branch peaks
    (max for sequential forks — branches never run concurrently)."""
    fork = flow.nodes[fork_id]
    total = 0.0
    for chain in flow.resolve_branches(fork):
        peak = 0.0
        for bid in chain:
            n = flow.nodes[bid]
            if n.kind == "agent" and n.model:
                peak = max(peak, node_footprint_gb(n.model, sizes, overhead) or 0.0)
        if fork.parallel:
            total += peak
        else:
            total = max(total, peak)
    return total


def free_gb(ollama_url: str) -> float | None:
    """VRAM free right now — the pessimistic of two views.

    nvidia-smi sees everything on the card (desktop, other runtimes);
    `ollama ps` also counts a model that is still being loaded.
    """
    gb = detect_gb()
    if gb is None:
        return None
    total, used = gb
    return max(0.0, total - max(used, used_gb(ollama_url) or 0.0))
