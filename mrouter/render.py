"""Scorecard and changelog rendering."""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .aa import AAModel
from .policy import DIFFICULTIES, choose, eligible, elo_scale
from .routes import Routes
from .scoring import TASK_TYPES, task_score

ENVS = ("t3", "claude-code")
NONE_CELL = "—"
RANK_ROWS = 10
SYNTHETIC_LINE = "Synthetic test data — run refresh.py with a real API key."


def _cell(routes: Routes, pick) -> str:
    model = next(m for m in routes.models if m.key == pick.model_key)
    route = next(r for r in model.routes if r.provider == pick.provider and r.model == pick.t3_model)
    if route.effort_option:
        effort = f"{pick.options[route.effort_option]}"
    else:
        effort = "no effort setting"
    return f"{pick.model_name} via {pick.provider} ({effort})"


def picks_table(routes: Routes, aa_by_key: Dict[str, AAModel], now: float,
                efforts_by_key: Optional[Dict[str, Dict[str, AAModel]]] = None) -> Dict[str, Dict[str, Dict[str, str]]]:
    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    for tkey, task in TASK_TYPES.items():
        out[tkey] = {}
        for diff in DIFFICULTIES:
            row: Dict[str, str] = {}
            for env in ENVS:
                cands = eligible(task, diff, routes, aa_by_key, env, efforts_by_key=efforts_by_key)
                picks, _, _ = choose(task, diff, cands, {}, now, env)
                row[env] = _cell(routes, picks[0]) if picks else NONE_CELL
            out[tkey][diff] = row
    return out


def _rankings(routes: Routes, aa_by_key: Dict[str, AAModel],
              efforts_by_key: Optional[Dict[str, Dict[str, AAModel]]] = None):
    """Groups of (labels, rows) where rows are (model, aa, score, source), best first. Elo is scaled as in picks."""
    groups: Dict[tuple, Tuple[List[str], list]] = {}
    elo = elo_scale(aa_by_key, efforts_by_key)
    for tkey, task in TASK_TYPES.items():
        rows = []
        for m in routes.models:
            aa = aa_by_key.get(m.key)
            if aa is None:
                continue
            score, source = task_score(aa, task, elo)
            if score is not None:
                rows.append((m, aa, score, source))
        rows.sort(key=lambda r: -r[2])  # stable: ties keep catalog order
        sig = tuple((r[0].key, round(r[2], 6)) for r in rows)
        groups.setdefault(sig, ([], rows))[0].append(task.label)
    return list(groups.values())


def _esc(s: str) -> str:
    return s.replace("|", "\\|")


def render_scorecard(fetched: str, tier: str, routes: Routes, aa_by_key: Dict[str, AAModel], table: Dict,
                     unmatched: List[str], synthetic: bool = False,
                     efforts_by_key: Optional[Dict[str, Dict[str, AAModel]]] = None) -> str:
    L: List[str] = ["# Model Router Scorecard", "",
                    f"Scores: Artificial Analysis (artificialanalysis.ai), {tier} tier, fetched {fetched[:10]}.", ""]
    if synthetic:
        L += [SYNTHETIC_LINE, ""]
    para = ("These are fallback picks computed with neutral usage. `pick.py` balances usage live, "
            "so real picks can differ. Rankings use each model's AA row with the highest overall intelligence index, "
            "usually its top effort; picks use its score at the effort it runs at.")
    if tier == "free":
        para += (" On the free tier, coding, research, long documents and screenshots all rank by "
                 "the overall intelligence index.")
    L += [para, "", "## Picks", "", "| Type | Difficulty | T3 | Plain Claude Code |", "|---|---|---|---|"]
    for tkey, task in TASK_TYPES.items():
        for diff in DIFFICULTIES:
            row = table[tkey][diff]
            L.append(f"| {task.label} | {diff} | {_esc(row['t3'])} | {_esc(row['claude-code'])} |")
    L += ["", "## Rankings", ""]
    for labels, rows in _rankings(routes, aa_by_key, efforts_by_key):
        L += [f"### {', '.join(labels)}", "",
              "| Model | Score (source) | AA cost/task | Vision | Routes (ok providers) |", "|---|---|---|---|---|"]
        for m, aa, score, source in rows[:RANK_ROWS]:
            cost = "n/a" if aa.cost_per_task is None else f"${aa.cost_per_task:.2f}" + ("~" if aa.cost_estimated else "")
            provs = ", ".join(dict.fromkeys(r.provider for r in m.routes if r.status == "ok")) or "none"
            L.append(f"| {m.name} | {score:.1f} ({source}) | {cost} | {'yes' if m.vision else 'no'} | {provs} |")
        L.append("")
    L += ["## Unmatched", "", "Models in `routes.json` with no Artificial Analysis data:", ""]
    L += [f"- {n}" for n in unmatched] or ["- none"]
    return "\n".join(L) + "\n"


def diff_picks(old: Dict, new: Dict) -> List[str]:
    lines: List[str] = []
    for tkey, diffs in new.items():
        for diff, envs in diffs.items():
            for env, cell in envs.items():
                before = old.get(tkey, {}).get(diff, {}).get(env, NONE_CELL)
                if before != cell:
                    lines.append(f"{tkey}/{diff} ({env}): {before} → {cell}")
    return lines


def render_changelog_entry(day: str, diffs: List[str], unmatched: List[str], new_aa_names: List[str]) -> str:
    L = [f"## {day}", "", "Pick changes:"]
    L += [f"- {d}" for d in diffs] or ["- none"]
    L += ["", "Unmatched routes.json models: " + (", ".join(unmatched) or "none")]
    if new_aa_names:
        L += ["", "New AA models, candidates to add to routes.json: " + ", ".join(new_aa_names)]
    return "\n".join(L) + "\n"
