"""Task types and per-task scoring of Artificial Analysis model records."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple

from .aa import AAModel

ELO_KEY = "gdpval_aa_elo"


@dataclass(frozen=True)
class TaskType:
    key: str
    label: str
    free_capabilities: Tuple[str, ...]
    pro_benchmarks: Tuple[str, ...]
    needs_vision: bool = False
    floor_only: bool = False


def _t(key, label, caps, bench, **flags):
    return key, TaskType(key, label, caps, bench, **flags)


TASK_TYPES: Dict[str, TaskType] = dict([
    _t("coding", "Coding", (), ("terminalbench_v4_1", "frontiercode_v2_0")),
    _t("research", "Research and fact-finding", (),
       ("hle", "gpqa_diamond", "aa_omniscience_non_hallucination_rate")),
    _t("science", "Science and technical", ("healthcare", "engineering"),
       ("gpqa_diamond", "healthbench", "scicode")),
    _t("writing", "Business writing", ("strategy_ops",), (ELO_KEY, "ifbench")),
    _t("analysis", "Analysis and strategy", ("finance", "strategy_ops", "economics"), (ELO_KEY,)),
    _t("legal", "Legal and contracts", ("legal",), ()),
    _t("long-docs", "Long documents", (), ("aa_lcr",)),
    _t("visual", "Screenshots and visuals", (), ("mmmu_pro",), needs_vision=True),
    _t("quick", "Quick and mechanical", (), (), floor_only=True),
])


def elo_range(models: Iterable[AAModel]) -> Optional[Tuple[float, float]]:
    """Lowest and highest GDPval Elo among `models`, used to put Elo on a 0-100 scale (Pro tier data only)."""
    elos = [m.benchmarks[ELO_KEY] for m in models if ELO_KEY in m.benchmarks]
    return (min(elos), max(elos)) if len(elos) >= 2 else None


def _mean(vals: List[float]) -> float:
    return sum(vals) / len(vals)


def task_score(m: AAModel, t: TaskType,
               elo_range: Optional[Tuple[float, float]] = None) -> Tuple[Optional[float], str]:
    caps = [float(m.capabilities[k]) for k in t.free_capabilities
            if m.capabilities.get(k) is not None]
    bench: List[float] = []
    for k in t.pro_benchmarks:
        v = m.benchmarks.get(k)
        if v is None:
            continue
        if k == ELO_KEY:
            if elo_range is None:
                continue
            lo, hi = elo_range
            if hi == lo:
                continue
            bench.append(max(0.0, min(100.0, (v - lo) / (hi - lo) * 100.0)))
        else:
            bench.append(v * 100.0 if v <= 1.0 else float(v))
    if bench:
        return _mean(caps + bench), "benchmarks"
    if caps:
        return _mean(caps), "capabilities"
    return m.intelligence, "overall"
