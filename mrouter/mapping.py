"""Add the routes T3 Code offers for new models: read `orchestrator_capabilities` results and add each offer whose
name matches a new Artificial Analysis model (a new entry) or a catalogued one (a new route). It never changes or
removes existing routes, and every added route starts unchecked until a ping marks it. Two changes to existing
entries: a model AA now lists under its own name gets that AA name, and a model whose routes are all labelled as a
newer version of it takes that version's name, keeping its older AA names (it is scored by the newest)."""
from __future__ import annotations

import copy
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .aa import AAModel, _run_settings, display_name, exact_name, vendor_of
from .policy import creator_vendors, match_aa, new_models, rows_by_name, scored_names
from .routes import _SUBSCRIPTIONS, LEVELS, NEVER_VALUES, PIN_OFF, ModelEntry, Route, Routes, forbidden

EFFORT_WORDS = ("effort", "reason", "think", "variant")  # in order of preference
LOOKED_UP = "new-models.json"  # in data/: each new model `map` found no route for, and the day it looked
LOOK_AGAIN_DAYS = 7  # a provider may offer the model by then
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


def offer_names(model_id: str, label: str) -> List[str]:
    """Names an offer may match, best first: its label, then its id ("claude-fable-5-2" also as "claude fable 5.2").
    A label naming a variant in parentheses ("Gemini Helium (Lite)") is the only name."""
    if any(not _run_settings(g) for g in re.findall(r"\(([^)]*)\)", label)):
        return [exact_name(label)]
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
    """The option that sets reasoning effort: one the provider's routes in routes.json already use, else the one
    named most like an effort setting. An option that merely shares level names (verbosity) is not it."""
    usable = [o for o in options if _levels(o)]
    known = set(known_ids)
    for o in usable:
        if o["id"] in known:
            return o
    for word in EFFORT_WORDS:
        for o in usable:
            if word in o["id"].lower():
                return o
    return None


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
    m = re.fullmatch(r"(\d{1,9}(?:\.\d{1,3})?)([km]?)", str(value).strip().lower())
    return int(float(m.group(1)) * {"": 1, "k": 1000, "m": 1000000}[m.group(2)]) if m else None


def context_window(options: List[Dict[str, Any]]) -> Optional[int]:
    """The context window a route gets from an offer's `contextWindow` option ("1m" is 1000000): its default, which
    is what runs when the option isn't sent, else the smallest it offers. None without the option."""
    for o in options:
        if o["id"] == "contextWindow" and isinstance(o.get("values"), list):
            sizes = [t for t in (_tokens(v) for v in o["values"]) if t]
            return _tokens(o.get("default")) or (min(sizes) if sizes else None)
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
        if not isinstance(pid, str) or p.get("canRunChildTask") is False or pid not in in_use or not (pid in _SUBSCRIPTIONS or pid in pooled):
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


def _relabel_blocker(m: ModelEntry, seen: Dict[Tuple[str, str], AAModel], newest: str) -> Optional[str]:
    """Why model `m` can't become the newer model its routes in `seen` are now labelled as, or None."""
    models = {a.base_name: a for a in seen.values()}
    a = next(iter(models.values()))
    if len(models) > 1:
        return "its routes are labelled as different models"
    if family(display_name(a.name)) != family(m.name):
        return "that is not a version of %s" % m.name
    if not (a.release_date and newest and a.release_date > newest):
        return "Artificial Analysis doesn't date it after %s" % m.name
    if not {(r.provider, r.model) for r in m.routes} <= set(seen):
        return "%s's other routes may still serve it" % m.name
    return None


def learn_aa_names(routes: Routes, aa_models: List[AAModel]) -> List[str]:
    """Give a catalogued model the AA name AA lists it under when its aa_names lack it: a model with no AA name yet,
    or one AA lists anew. Changes `routes` in place; returns report lines."""
    aa_by_key = match_aa(routes, aa_models)
    new_names = {a.base_name for a in new_models(routes, aa_models, aa_by_key)}
    known = {n for m in routes.models for n in m.aa_names}
    first_row: Dict[str, AAModel] = {}
    for a in aa_models:
        first_row.setdefault(exact_name(display_name(a.name)), a)
    lines = []
    for m in routes.models:
        a = first_row.get(exact_name(m.name))
        if a is not None and a.base_name not in known and (m.key not in aa_by_key or a.base_name in new_names):
            m.aa_names.append(a.base_name)
            known.add(a.base_name)
            lines.append("%s now matches Artificial Analysis's %s" % (m.name, display_name(a.name)))
    return lines


def map_offers(routes: Routes, aa_models: List[AAModel], docs: List[Any], day: str) -> Tuple[List[str], bool]:
    """Add the offers in `docs` to `routes` in place. Returns report lines and whether anything changed."""
    lines = learn_aa_names(routes, aa_models)  # first, so a vendor's first AA match sets its baseline for new models
    changed = bool(lines)
    aa_by_key = match_aa(routes, aa_models)
    new = new_models(routes, aa_models, aa_by_key)
    learnt = creator_vendors(routes, aa_by_key)
    by_name = rows_by_name(aa_models)
    done = set()  # base names of new models now in the catalog
    explained = set()  # base names of new models a "skipped" or "not changed" line accounts for

    offers = _usable_offers(routes, docs)
    owner = {(r.provider, r.model): m for m in routes.models for r in m.routes}

    # A catalogued model id now labelled as a newer version of the model: its provider updated the model in place.
    pending = {exact_name(display_name(a.name)): a for a in new if a.base_name not in done}
    claims: Dict[str, Tuple[ModelEntry, Dict[Tuple[str, str], AAModel]]] = {}
    for (pid, mid), o in offers.items():
        m, a = owner.get((pid, mid)), pending.get(exact_name(o["label"]))
        if m is not None and a is not None:
            claims.setdefault(m.key, (m, {}))[1][(pid, mid)] = a
    for m, seen in claims.values():
        ids = ", ".join("%s %s" % x for x in sorted(seen))
        newest = max((a.release_date for n in m.aa_names for a in by_name.get(n, [])), default="")
        a = next(iter(seen.values()))
        why = "another model took it" if a.base_name in done else _relabel_blocker(m, seen, newest)
        if why is None:
            lines.append("%s is now %s (%s is labelled that)" % (m.name, display_name(a.name), ids))
            m.name = display_name(a.name)
            m.aa_names.append(a.base_name)
            done.add(a.base_name)
            changed = True
        else:
            labels = sorted({display_name(x.name) for x in seen.values()})
            lines.append("not changed: %s is labelled %s; %s" % (ids, " and ".join(labels), why))
            explained.update(x.base_name for x in seen.values())

    # Offers for new models (new entries) and for catalogued ones on providers that lack them (new routes). An entry
    # matches its own name and its current AA names, unless an AA name stands for two models ("Qwen4.2 Max" and
    # "Qwen4.2" both normalize to "qwen4.2").
    shown: Dict[str, set] = {}
    for a in aa_models:
        shown.setdefault(a.base_name, set()).add(exact_name(display_name(a.name)))
    targets: Dict[str, Any] = {}
    for m in routes.models:
        for n in [exact_name(m.name)] + sorted(n for n in scored_names(m, by_name) if shown.get(n) == {n}):
            targets.setdefault(n, m)
    for a in new:
        if a.base_name not in done:
            targets.setdefault(exact_name(display_name(a.name)), a)
    groups: Dict[int, Tuple[Any, Dict[str, List[Tuple[str, Offer]]]]] = {}
    for (pid, mid), o in offers.items():
        if (pid, mid) in owner:
            continue
        hit = next((targets[n] for n in offer_names(mid, o["label"]) if n in targets), None)
        if hit is not None:
            groups.setdefault(id(hit), (hit, {}))[1].setdefault(pid, []).append((mid, o))

    effort_ids: Dict[str, set] = {}
    pools: Dict[str, str] = {}
    for m in routes.models:
        for r in m.routes:
            if r.effort_option:
                effort_ids.setdefault(r.provider, set()).add(r.effort_option)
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
            mid, o = group[0]
            window = context_window(_options(o))
            route = make_route(pid, o, pools.get(pid, ""), day, effort_ids.get(pid, ()))
            if len(group) > 1:
                lines.append("skipped %s: %d offers for %s (%s)" % (pid, len(group), name, ", ".join(g[0] for g in group)))
            elif route is None:
                lines.append("skipped %s %s: it defaults to a never-route setting" % (pid, mid))
            elif not is_new and window and window < target.context_tokens:
                lines.append("skipped %s %s: its context window (%d tokens) is smaller than %s's (%d)"
                             % (pid, mid, window, name, target.context_tokens))
            else:
                added.append(route)
                windows += [window] if window else []
                continue
            if is_new:
                explained.add(target.base_name)
        if not added:
            continue
        if is_new:
            vendor = learnt.get((target.creator or "").lower()) or vendor_of(target.creator)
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


def new_now(routes: Routes, aa_models: List[AAModel]) -> List[AAModel]:
    """The new models as `map` would see them: after learning AA names, on a copy of `routes`."""
    probe = copy.deepcopy(routes)
    learn_aa_names(probe, aa_models)
    return new_models(probe, aa_models, match_aa(probe, aa_models))


def looked_up(routes: Routes, aa_models: List[AAModel], day: str) -> Dict[str, str]:
    """What `map` records once it has run on `routes`: the models that are still new, each with the day it looked."""
    return {a.base_name: day for a in new_models(routes, aa_models, match_aa(routes, aa_models))}


def to_look_up(looked_up_file: Path, routes: Routes, aa_models: List[AAModel], day: str) -> List[str]:
    """Names of the new models no `map` run has looked up in the last LOOK_AGAIN_DAYS days."""
    try:
        seen = json.loads(looked_up_file.read_text())
    except (OSError, ValueError):
        seen = {}
    names = []
    for a in new_now(routes, aa_models):
        try:
            age = (date.fromisoformat(day) - date.fromisoformat(seen[a.base_name])).days
        except (KeyError, TypeError, ValueError):  # no record, or not one this code wrote
            age = LOOK_AGAIN_DAYS + 1
        if age > LOOK_AGAIN_DAYS:
            names.append(display_name(a.name))
    return names
