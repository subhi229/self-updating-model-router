"""Artificial Analysis data API client (stdlib only)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

AA_BASE = "https://artificialanalysis.ai/api/v2"
ENDPOINTS = {"free": "/language/models/free", "pro": "/language/models"}
INTELLIGENCE_KEY = "artificial_analysis_intelligence_index"
CAPABILITY_KEYS = {
    "finance": "artificial_analysis_finance_and_accounting_index",
    "strategy_ops": "artificial_analysis_strategy_and_ops_index",
    "legal": "artificial_analysis_legal_index",
    "healthcare": "artificial_analysis_healthcare_and_medical_index",
    "engineering": "artificial_analysis_engineering_index",
    "economics": "artificial_analysis_economics_index",
}
KEYCHAIN_SERVICE = "artificialanalysis-api-key"
ESTIMATE_INPUT_TOKENS = 50_000
ESTIMATE_OUTPUT_TOKENS = 10_000
MAX_PAGES = 50

_EXCLUDED_EVAL_KEYS = (
    {INTELLIGENCE_KEY, "artificial_analysis_coding_index", "artificial_analysis_agentic_index"}
    | set(CAPABILITY_KEYS.values())
)
_TRAILING = {"low", "medium", "high", "xhigh", "max", "minimal", "none",
             "reasoning", "non", "default", "fallback"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # reasoning efforts AA names its rows by, lowest first


class AAError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


@dataclass
class AAModel:
    id: str
    slug: str
    name: str
    base_name: str
    creator: str
    intelligence: Optional[float]
    capabilities: Dict[str, Optional[float]]
    benchmarks: Dict[str, float]
    cost_per_task: Optional[float]
    cost_estimated: bool
    price_in: Optional[float]
    price_out: Optional[float]
    release_date: str = ""
    # Seconds AA's benchmark tasks take the model, each on average. Estimated ones run several times too long:
    # only the ratio between two of them means anything, and one is never compared with an exact time.
    task_seconds: Optional[float] = None
    time_estimated: bool = False


# AA creator names, lowercased, to routes.json vendors.
CREATOR_VENDOR = {
    "anthropic": "anthropic", "openai": "openai", "google": "google", "xai": "xai",
    "moonshot ai": "moonshot", "moonshot": "moonshot", "z ai": "zhipu", "zhipu ai": "zhipu",
    "zhipu": "zhipu", "alibaba": "alibaba", "qwen": "alibaba", "minimax": "minimax",
    "xiaomi": "xiaomi", "tencent": "tencent", "deepseek": "deepseek", "meituan": "meituan",
    "longcat": "meituan", "kimi": "moonshot", "spacexai": "xai", "spacex ai": "xai", "z.ai": "zhipu"}


def vendor_of(creator: str) -> str:
    c = (creator or "").lower().strip()
    return CREATOR_VENDOR.get(c) or c.replace(" ", "")


def display_name(name: str) -> str:
    """An AA row's model name without the parentheses that name its effort or mode: "GPT-6.3 Astra (Low)" gives
    "GPT-6.3 Astra"."""
    return re.sub(r"\s*\([^)]*\)", "", name).strip()


def normalize_name(name: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", name.lower())
    s = re.sub(r"[-_,]", " ", s)
    toks = s.split()
    while toks and toks[-1] in _TRAILING:
        toks.pop()
    return " ".join(toks)


def _run_settings(words: str) -> bool:
    return all(w in _TRAILING for w in re.findall(r"[a-z]+", words.lower()))


def exact_name(name: str) -> str:
    """A name to match on: lowercased, separators as spaces, parenthesised run settings ("(High)", "(Xhigh, Default
    Fallback)") dropped. Other words stay, so "Gemini Helium (Lite)" and "Qwen4.2" don't match "Gemini Helium" and
    "Qwen4.2 Max"."""
    def group(m: "re.Match[str]") -> str:
        return " " if _run_settings(m.group(1)) else " %s " % m.group(1)
    return " ".join(re.sub(r"[-_,]", " ", re.sub(r"\(([^)]*)\)", group, name.lower())).split())


def effort_of(name: str) -> Optional[str]:
    """The reasoning effort an AA row was run at, from the parentheses in its name: "Claude Opus 5.5 (Xhigh,
    Default Fallback)" gives "xhigh". None when they give no effort or the row ran without reasoning. Words outside
    them are part of the model's name ("Qwen4 Max")."""
    words = re.findall(r"[a-z]+", " ".join(re.findall(r"\(([^)]*)\)", name.lower())))
    if "non" in words:
        return None
    return next((w for w in words if w in EFFORTS), None)


def key_file(env: Mapping[str, str] = os.environ) -> Path:
    """Where the AA key may be stored as a plain file (chmod 600): $XDG_CONFIG_HOME/model-router/aa-api-key."""
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "model-router" / "aa-api-key"


def find_api_key(env: Mapping[str, str] = os.environ, run=subprocess.run) -> Tuple[Optional[str], str]:
    """(key, where it was found). Looks in $AA_API_KEY, then the key file, then the macOS Keychain."""
    key = (env.get("AA_API_KEY") or "").strip()
    if key:
        return key, "environment variable AA_API_KEY"
    path = key_file(env)
    try:
        key = path.read_text().strip()
    except OSError:
        key = ""
    if key:
        return key, "key file %s" % path
    try:
        r = run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return None, ""
    if r.returncode != 0:
        return None, ""
    key = (r.stdout or "").strip()
    return (key, "macOS Keychain item %s" % KEYCHAIN_SERVICE) if key else (None, "")


def get_api_key(env: Mapping[str, str] = os.environ, run=subprocess.run) -> Optional[str]:
    return find_api_key(env, run)[0]


def fetch_all(api_key: str, tier: str = "free", opener=urllib.request.urlopen,
              timeout: float = 30) -> Dict[str, Any]:
    path = ENDPOINTS[tier]
    items: List[Any] = []
    raw_tier = tier
    page = 1
    while True:
        req = urllib.request.Request(f"{AA_BASE}{path}?page={page}",
                                     headers={"x-api-key": api_key, "Accept": "application/json"})
        try:
            with opener(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise AAError(f"AA HTTP {e.code}", status=e.code) from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise AAError(f"AA request failed: {type(e).__name__}", status=None) from e
        # An error sent as a normal answer has no data: taking it for the last page would cut the scores short.
        if not (isinstance(body, dict) and isinstance(body.get("data"), list)):
            raise AAError(f"AA page {page} has no data list", status=None)
        raw_tier = body.get("tier", raw_tier)
        items.extend(body["data"])
        pagination = body.get("pagination") or {}
        total = pagination.get("total_pages")
        if not pagination.get("has_more") or (isinstance(total, int) and not isinstance(total, bool)
                                               and page >= total):
            break
        if page >= MAX_PAGES:
            raise AAError(f"AA pagination exceeded {MAX_PAGES} pages", status=None)
        page += 1
    return {"tier": raw_tier,
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": items}


def read_saved(path: Path) -> Optional[Dict[str, Any]]:
    """The saved AA data at `path`, or None when there is none, it can't be read (a write cut short) or it holds
    no list of models: the caller fetches again, as if it were missing."""
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) and isinstance(raw.get("data"), list) else None


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _above_zero(v: Any) -> Optional[float]:
    n = _num(v)
    return n if n is not None and n > 0 else None


def _performance(it: Dict[str, Any]) -> Dict[str, Any]:
    v3 = it.get("performance_v3")
    return v3 if isinstance(v3, dict) else {}


def _exact_seconds(it: Dict[str, Any]) -> Optional[float]:
    """AA's own time per task. Only the paid data has it."""
    return _above_zero(_performance(it).get("time_per_task_seconds"))


def parse_models(raw: Dict[str, Any]) -> List[AAModel]:
    out: List[AAModel] = []
    items = raw.get("data", [])
    # Where AA timed any row, a row it didn't time goes without: an estimate beside exact times would be compared
    # with them.
    timed = any(_exact_seconds(it) is not None for it in items)
    for it in items:
        ev = it.get("evaluations") or {}
        pricing = it.get("pricing") or {}
        p_in = _num(pricing.get("price_1m_input_tokens"))
        p_out = _num(pricing.get("price_1m_output_tokens"))
        cost = _num((((it.get("artificial_analysis_intelligence_index_cost") or {})
                      .get("cost_per_task")) or {}).get("total_cost"))
        seconds, speed = _exact_seconds(it), _above_zero(_performance(it).get("mean_output_tokens_per_second"))
        time_estimated = False
        if seconds is None and not timed and _above_zero(cost) and _above_zero(p_out) and speed:
            # The task's cost at the output price is roughly its output tokens; at the output speed, its time.
            # Input tokens are in the cost too, so this runs long.
            seconds = cost * 1e6 / p_out / speed
            time_estimated = True
        estimated = False
        if cost is None and p_in is not None and p_out is not None:
            cost = (p_in * ESTIMATE_INPUT_TOKENS + p_out * ESTIMATE_OUTPUT_TOKENS) / 1e6
            estimated = True
        name = it.get("name", "")
        out.append(AAModel(
            id=it.get("id", ""), slug=it.get("slug", ""), name=name,
            base_name=normalize_name(name),
            creator=(it.get("model_creator") or {}).get("name", ""),
            intelligence=_num(ev.get(INTELLIGENCE_KEY)),
            capabilities={k: _num(ev.get(v)) for k, v in CAPABILITY_KEYS.items()},
            benchmarks={k: float(v) for k, v in ev.items()
                        if k not in _EXCLUDED_EVAL_KEYS and _num(v) is not None},
            cost_per_task=cost, cost_estimated=estimated, price_in=p_in, price_out=p_out,
            release_date=it.get("release_date") or "", task_seconds=seconds, time_estimated=time_estimated))
    return out
