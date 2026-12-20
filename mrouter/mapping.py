"""Add the routes T3 Code offers for new models: read `orchestrator_capabilities` results and add each offer whose
name matches a new Artificial Analysis model (a new entry) or a catalogued one (a new route). It never changes or
removes existing routes, and every added route starts unchecked until a ping marks it. The one change to an existing
entry: a model whose only route is now labelled as a newer version becomes that version."""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .aa import _TRAILING, AAModel, display_name, vendor_of
from .policy import creator_vendors, match_aa, new_models
from .routes import _SUBSCRIPTIONS, LEVELS, ModelEntry, Route, Routes

PIN_OFF = ("ultracode", "fastMode")  # modes the never-route rules keep off: sent as false whenever offered
NEVER_VALUES = ("ultra", "ultrathink")
EFFORT_ID = re.compile(r"effort|reason|think|variant", re.I)
Offer = Dict[str, Any]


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


def _options(offer: Offer) -> List[Dict[str, Any]]:
    opts = offer.get("options")
    return [o for o in opts if isinstance(o, dict) and isinstance(o.get("id"), str)] if isinstance(opts, list) else []


def forbidden(driver: str, model_id: str, label: str) -> bool:
    """Models the never-route rules exclude: Cursor Auto, Antigravity orchestrators, OpenCode models outside the
    OpenCode Go subscription (`opencode/` and other pay-as-you-go prefixes), free and contributor models."""
    text = (model_id + " " + label).lower()
    return ("free" in re.split(r"[^a-z0-9]+", text) or "contributor" in text
            or model_id.startswith("gemini-pro-orchestrator") or (driver == "cursor" and model_id == "default")
            or (driver == "opencode" and not model_id.startswith("opencode-go/")))


def exact_name(name: str) -> str:
    """A name to match on: lowercased, separators as spaces, parenthesised run settings ("(High)", "(Xhigh, Default
    Fallback)") dropped. Other words stay, so "Gemini Helium (Lite)" and "Qwen4.2" don't match "Gemini Helium" and
    "Qwen4.2 Max"."""
    def group(m: "re.Match[str]") -> str:
        return " " if all(w in _TRAILING for w in re.findall(r"[a-z]+", m.group(1))) else " %s " % m.group(1)
    return " ".join(re.sub(r"[-_,]", " ", re.sub(r"\(([^)]*)\)", group, name.lower())).split())


def offer_names(model_id: str, label: str) -> List[str]:
    """Names an offer may match, best first: its label, then its id ("claude-fable-5-2" also as "claude fable 5.2")."""
    tail = model_id.rsplit("/", 1)[-1]
    names = [exact_name(label), exact_name(tail), exact_name(re.sub(r"(?<=\d)-(?=\d)", ".", tail))]
    return [n for i, n in enumerate(names) if n and n not in names[:i]]


def family(name: str) -> str:
    """A model's name without its version: "Claude Fable 5.3" and "Qwen4.1 Plus" give "claude fable", "qwen plus"."""
    words = (re.sub(r"[\d.]+", "", w) for w in exact_name(name).split())
    return " ".join(w for w in words if w)


def _levels(option: Dict[str, Any]) -> List[str]:
    values = option.get("values")
    return [lvl for lvl in LEVELS if isinstance(values, list) and lvl in values]


def effort_option(options: List[Dict[str, Any]], known_ids: Iterable[str]) -> Optional[Dict[str, Any]]:
    """The option that sets reasoning effort: one routes.json already uses as an effort option, else one named like
    an effort setting. An option that merely shares level names (verbosity) is not it."""
    usable = [o for o in options if _levels(o)]
    known = set(known_ids)
    return (next((o for o in usable if o["id"] in known), None)
            or next((o for o in usable if EFFORT_ID.search(o["id"])), None))


def effort_shape(option: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Dict[str, str], str]:
    """The effort option id, level values and top level. A level the model doesn't offer sends the nearest lower one
    it does (the lowest, below its range); values outside the levels (minimal, ultra, ultrathink) are never sent.
    No effort option: a fixed-effort route."""
    if option is None:
        return None, {lvl: "" for lvl in LEVELS}, "max"
    offered = _levels(option)
    values = {}
    for lvl in LEVELS:
        lower = [v for v in offered if LEVELS.index(v) <= LEVELS.index(lvl)]
        values[lvl] = lower[-1] if lower else offered[0]
    return option["id"], values, offered[-1]


def _tokens(value: Any) -> Optional[int]:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", str(value).strip().lower())
    return int(float(m.group(1)) * {"": 1, "k": 1000, "m": 1000000}[m.group(2)]) if m else None


def context_window(options: List[Dict[str, Any]]) -> Optional[int]:
    """The largest context window an offer's `contextWindow` option allows ("1m" is 1000000), if it has one."""
    for o in options:
        if o["id"] == "contextWindow" and isinstance(o.get("values"), list):
            sizes = [t for t in (_tokens(v) for v in o["values"]) if t]
            if sizes:
                return max(sizes)
    return None


def make_route(provider: str, offer: Offer, pool: str, day: str, known_ids: Iterable[str]) -> Optional[Route]:
    """An unchecked route for `offer`, or None when the offer defaults to a never-route setting it can't be kept
    from (an effort that only offers ultrathink, say)."""
    opts = _options(offer)
    eff = effort_option(opts, known_ids)
    if any(o is not eff and o["id"] not in PIN_OFF and o.get("default") in NEVER_VALUES for o in opts):
        return None
    option, values, top = effort_shape(eff)
    return Route(provider=provider, model=offer["id"], effort_option=option, effort_values=values, max_level=top,
                 fixed_options={o["id"]: False for o in opts if o["id"] in PIN_OFF}, status="unchecked",
                 checked=None, note="added automatically " + day, pool=pool)


def new_entry(routes: Routes, aa_by_key: Dict[str, AAModel], a: AAModel, vendor: str,
              window: Optional[int]) -> Optional[ModelEntry]:
    """A catalog entry for new model `a`. Vision and context come from the newest model of its family, or of its
    vendor when the family is new; it is premium or scarce only if its family is. A smaller context window the
    providers state caps the context."""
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
                      context_tokens=min(t.context_tokens, window or t.context_tokens),
                      premium=bool(kin) and t.premium, scarce=bool(kin) and t.scarce)


def _label(r: Route) -> str:
    return "%s %s%s" % (r.provider, r.model, "" if r.effort_option else " (fixed effort)")


def _usable_offers(routes: Routes, docs: List[Any]) -> Dict[Tuple[str, str], Offer]:
    """(provider, model id) to offer, for the offers on providers routes.json already uses: enabled, with a working
    route, and for a second account a pool to count its usage. Never-route models are left out."""
    in_use = {r.provider for m in routes.models for r in m.routes if r.status == "ok"}
    pooled = {r.provider for m in routes.models for r in m.routes if r.pool}
    out: Dict[Tuple[str, str], Offer] = {}
    for p in providers_in(docs):
        pid = p.get("providerInstanceId")
        if p.get("canRunChildTask") is False or pid not in in_use or not (pid in _SUBSCRIPTIONS or pid in pooled):
            continue
        driver = p.get("driverKind") or pid
        models = p.get("models")
        for o in models if isinstance(models, list) else []:
            if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not o["id"]:
                continue
            label = o.get("label") if isinstance(o.get("label"), str) else ""
            if not forbidden(driver, o["id"], label):
                out.setdefault((pid, o["id"]), dict(o, label=label))
    return out


def map_offers(routes: Routes, aa_models: List[AAModel], docs: List[Any], day: str) -> Tuple[List[str], bool]:
    """Add the offers in `docs` to `routes` in place. Returns report lines and whether anything changed."""
    aa_by_key = match_aa(routes, aa_models)
    new = new_models(routes, aa_models, aa_by_key)
    learnt = creator_vendors(routes, aa_by_key)
    lines: List[str] = []
    done = set()  # base names of new models now in the catalog
    explained = set()  # base names of new models a "skipped" or "not changed" line accounts for
    changed = False

    # A catalogued model under the name AA now lists (it had no AA name yet, or another one).
    entries = {exact_name(m.name): m for m in routes.models}
    for a in new:
        m = entries.get(exact_name(display_name(a.name)))
        if m is not None:
            m.aa_names.append(a.base_name)
            done.add(a.base_name)
            changed = True
            lines.append("%s now matches Artificial Analysis's %s" % (m.name, display_name(a.name)))
    targets: Dict[str, Any] = dict(entries)
    for a in new:
        targets.setdefault(exact_name(display_name(a.name)), a)

    offers = _usable_offers(routes, docs)
    owner = {(r.provider, r.model): m for m in routes.models for r in m.routes}

    # A catalogued model id now labelled as a newer model: its provider updated the model in place.
    relabelled: Dict[str, Tuple[ModelEntry, AAModel, set]] = {}
    for (pid, mid), o in offers.items():
        m, a = owner.get((pid, mid)), targets.get(exact_name(o["label"]))
        if m is not None and isinstance(a, AAModel) and a.base_name not in done:
            relabelled.setdefault(m.key, (m, a, set()))[2].add((pid, mid))
    for m, a, seen in relabelled.values():
        ids = ", ".join("%s %s" % x for x in sorted(seen))
        if a.base_name in done:
            continue
        if {(r.provider, r.model) for r in m.routes} <= seen:
            lines.append("%s is now %s (%s is labelled that)" % (m.name, display_name(a.name), ids))
            m.name, m.aa_names = display_name(a.name), [a.base_name]
            targets[exact_name(m.name)] = m
            done.add(a.base_name)
            changed = True
        else:
            lines.append("not changed: %s is labelled %s, but %s's other routes may still serve %s"
                         % (ids, display_name(a.name), m.name, m.name))
            explained.add(a.base_name)

    groups: Dict[int, Tuple[Any, Dict[str, List[Tuple[str, Offer]]]]] = {}
    for (pid, mid), o in offers.items():
        if (pid, mid) in owner:
            continue
        hit = next((targets[n] for n in offer_names(mid, o["label"]) if n in targets), None)
        if hit is not None:
            groups.setdefault(id(hit), (hit, {}))[1].setdefault(pid, []).append((mid, o))

    known_ids = {r.effort_option for m in routes.models for r in m.routes if r.effort_option}
    pools: Dict[str, str] = {}
    for m in routes.models:
        for r in m.routes:
            if r.pool:
                pools.setdefault(r.provider, r.pool)
    for target, by_provider in groups.values():
        is_new = isinstance(target, AAModel)
        name = display_name(target.name) if is_new else target.name
        added: List[Route] = []
        windows: List[int] = []
        for pid, group in by_provider.items():
            if not is_new and any(r.provider == pid for r in target.routes):
                continue  # this provider already routes the model under another id
            route = make_route(pid, group[0][1], pools.get(pid, ""), day, known_ids) if len(group) == 1 else None
            if route is not None:
                added.append(route)
                windows += [w for w in [context_window(_options(group[0][1]))] if w]
                continue
            if len(group) > 1:
                lines.append("skipped %s: %d offers for %s (%s)" % (pid, len(group), name, ", ".join(g[0] for g in group)))
            else:
                lines.append("skipped %s %s: it defaults to a never-route setting" % (pid, group[0][0]))
            if is_new:
                explained.add(target.base_name)
        if not added:
            continue
        if is_new:
            vendor = learnt.get(target.creator.lower()) or vendor_of(target.creator)
            entry = new_entry(routes, aa_by_key, target, vendor, min(windows) if windows else None)
            if entry is None:
                continue
            entry.routes = added
            routes.models.append(entry)
            done.add(target.base_name)
            lines.append("added %s (new model): %s" % (entry.name, ", ".join(_label(r) for r in added)))
        else:
            target.routes += added
            lines.append("added to %s: %s" % (target.name, ", ".join(_label(r) for r in added)))
        changed = True

    if not changed:
        lines.insert(0, "nothing to add")
    left = [display_name(a.name) for a in new if a.base_name not in done | explained]
    if left:
        lines.append("still unmapped: %s (no provider offers %s yet)" % (", ".join(left), "it" if len(left) == 1 else "them"))
    return lines, changed
