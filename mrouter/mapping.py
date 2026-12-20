"""Add the routes T3 Code offers for new models: read `orchestrator_capabilities` results and add each offer whose
name matches a new Artificial Analysis model (a new entry) or a catalogued one (a new route). It only adds: existing
routes are never changed or removed, and every added route starts unchecked until a ping marks it."""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .aa import AAModel, display_name, normalize_name, vendor_of
from .policy import match_aa, new_models
from .routes import _SUBSCRIPTIONS, LEVELS, ModelEntry, Route, Routes


def providers_in(doc: Any) -> Iterable[Dict[str, Any]]:
    """The providers in an `orchestrator_capabilities` result, a list of results, or a list of providers."""
    if isinstance(doc, list):
        for x in doc:
            yield from providers_in(x)
    elif isinstance(doc, dict):
        if "providerInstanceId" in doc:
            yield doc
        else:
            yield from providers_in(doc.get("providers") or [])


def forbidden(driver: str, model_id: str, label: str) -> bool:
    """The model ids the never-route rules exclude: Cursor Auto, Antigravity orchestrators, pay-as-you-go
    `opencode/` models, free and contributor models."""
    words = set(re.split(r"[^a-z0-9]+", (model_id + " " + label).lower()))
    return (model_id.startswith("opencode/") or "free" in words or "contributor" in model_id.lower()
            or (driver == "cursor" and model_id == "default") or model_id.startswith("gemini-pro-orchestrator"))


def offer_names(model_id: str, label: str) -> List[str]:
    """Names an offer may match, best first: its label, then its id ("claude-fable-5-2" also as "claude fable 5.2")."""
    tail = model_id.rsplit("/", 1)[-1]
    names = [normalize_name(label), normalize_name(tail), normalize_name(re.sub(r"(?<=\d)-(?=\d)", ".", tail))]
    return [n for i, n in enumerate(names) if n and n not in names[:i]]


def family(name: str) -> str:
    """A model's name without its version: "Claude Fable 5.3" and "Qwen4.1 Plus" give "claude fable", "qwen plus"."""
    words = (re.sub(r"[\d.]+", "", w) for w in normalize_name(name).split())
    return " ".join(w for w in words if w)


def effort_shape(options: List[Dict[str, Any]]) -> Tuple[Optional[str], Dict[str, str], str]:
    """The effort option, level values and top level for a model's options. A level the model doesn't offer sends
    the nearest lower one it does (the lowest, below its range). Values outside the levels (minimal, ultra,
    ultrathink) are never sent. No level option: a fixed-effort route."""
    for o in options or []:
        values = o.get("values") or []
        offered = [lvl for lvl in LEVELS if lvl in values]
        if offered:
            out = {}
            for lvl in LEVELS:
                lower = [v for v in offered if LEVELS.index(v) <= LEVELS.index(lvl)]
                out[lvl] = lower[-1] if lower else offered[0]
            return o["id"], out, offered[-1]
    return None, {lvl: "" for lvl in LEVELS}, "max"


def _route(provider: str, offer: Dict[str, Any], pool: str, day: str) -> Route:
    option, values, top = effort_shape(offer.get("options") or [])
    fixed = {"fastMode": False} if any(o.get("id") == "fastMode" for o in offer.get("options") or []) else {}
    return Route(provider=provider, model=offer["id"], effort_option=option, effort_values=values, max_level=top,
                 fixed_options=fixed, status="unchecked", checked=None, note="added automatically " + day,
                 pool=pool)


def _entry(routes: Routes, aa_by_key: Dict[str, AAModel], a: AAModel) -> Optional[ModelEntry]:
    """A catalog entry for new model `a`. Vision, context and the premium and scarce flags come from the newest
    model of its family; with no family yet, vision and context come from its vendor's newest model."""
    vendor = vendor_of(a.creator)
    name = display_name(a.name)
    same = [m for m in routes.models if m.vendor.lower() == vendor]
    kin = [m for m in same if family(m.name) == family(name)]
    if not same:
        return None
    t = max(kin or same, key=lambda m: aa_by_key[m.key].release_date if m.key in aa_by_key else "")
    keys = {m.key for m in routes.models}
    base = re.sub(r"[^a-z0-9.]+", "-", name.lower()).strip("-")
    key, n = base, 2
    while key in keys:
        key, n = "%s-%d" % (base, n), n + 1
    return ModelEntry(key=key, name=name, vendor=t.vendor, aa_names=[a.base_name], vision=t.vision,
                      context_tokens=t.context_tokens, premium=bool(kin) and t.premium,
                      scarce=bool(kin) and t.scarce)


def _label(r: Route) -> str:
    return "%s %s%s" % (r.provider, r.model, "" if r.effort_option else " (fixed effort)")


def map_offers(routes: Routes, aa_models: List[AAModel], docs: List[Any], day: str) -> Tuple[List[str], bool]:
    """Add the offers in `docs` to `routes` in place. Returns report lines and whether anything changed."""
    aa_by_key = match_aa(routes, aa_models)
    new = new_models(routes, aa_models, aa_by_key)
    in_use = {r.provider for m in routes.models for r in m.routes if r.status == "ok"}
    pools = {}
    for m in routes.models:
        for r in m.routes:
            if r.pool:
                pools.setdefault(r.provider, r.pool)
    owner = {(r.provider, r.model): m for m in routes.models for r in m.routes}
    targets: Dict[str, Any] = {a.base_name: a for a in new}
    for m in routes.models:
        for n in m.aa_names + [normalize_name(m.name)]:
            targets[n] = m

    offers: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for p in providers_in(docs):
        pid = p.get("providerInstanceId")
        usable = pid in _SUBSCRIPTIONS or pid in pools  # a second account needs a pool to count its usage
        if p.get("canRunChildTask") is False or pid not in in_use or not usable:
            continue
        for o in p.get("models") or []:
            mid = o.get("id")
            if isinstance(mid, str) and mid and not forbidden(p.get("driverKind") or pid, mid, o.get("label") or ""):
                offers.setdefault((pid, mid), o)

    lines: List[str] = []
    # A catalogued model id now labelled as a newer model: its provider updated the model in place.
    aliased: Dict[str, ModelEntry] = {}
    for (pid, mid), o in offers.items():
        a = targets.get(normalize_name(o.get("label") or ""))
        m = owner.get((pid, mid))
        if m is not None and isinstance(a, AAModel) and a.base_name not in aliased:
            m.aa_names.append(a.base_name)
            aliased[a.base_name] = targets[a.base_name] = m
            lines.append("%s now also scores as %s (%s %s is labelled that)"
                         % (m.name, display_name(a.name), pid, mid))

    groups: Dict[Tuple[int, str], List[Tuple[str, Dict[str, Any]]]] = {}
    found: Dict[int, Any] = {}
    for (pid, mid), o in offers.items():
        if (pid, mid) in owner:
            continue
        hit = next((targets[n] for n in offer_names(mid, o.get("label") or "") if n in targets), None)
        if hit is not None:
            found[id(hit)] = hit
            groups.setdefault((id(hit), pid), []).append((mid, o))

    added: Dict[int, List[Route]] = {}
    for (tid, pid), group in groups.items():
        target = found[tid]
        name = target.name if isinstance(target, ModelEntry) else display_name(target.name)
        if isinstance(target, ModelEntry) and any(r.provider == pid for r in target.routes):
            continue  # this provider already routes the model under another id
        if len(group) > 1:
            lines.append("skipped %s: %d offers for %s (%s)" % (pid, len(group), name, ", ".join(g[0] for g in group)))
            continue
        added.setdefault(tid, []).append(_route(pid, group[0][1], pools.get(pid, ""), day))

    mapped, changed = set(aliased), bool(aliased)
    for tid, new_routes in added.items():
        target = found[tid]
        if isinstance(target, AAModel):
            entry = _entry(routes, aa_by_key, target)
            if entry is None:
                continue
            entry.routes = new_routes
            routes.models.append(entry)
            mapped.add(target.base_name)
            changed = True
            lines.append("added %s (new model): %s" % (entry.name, ", ".join(_label(r) for r in new_routes)))
        else:
            target.routes += new_routes
            changed = True
            lines.append("added to %s: %s" % (target.name, ", ".join(_label(r) for r in new_routes)))

    if not changed:
        lines.insert(0, "nothing to add")
    left = [display_name(a.name) for a in new if a.base_name not in mapped]
    if left:
        lines.append("still unmapped: %s (no provider offers %s yet)" % (", ".join(left), "it" if len(left) == 1 else "them"))
    return lines, changed
