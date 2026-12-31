"""Offline, unverified planning for a new three-round AKS SKU baseline.

plan(claim, policy, observations, now) accepts only the following JSON-shaped
inputs (all keys shown are required unless marked optional):

claim = {item: positive int, subscription: canonical lowercase UUID,
         family: str, regions: ordered distinct lowercase location names,
         itemCeiling: positive int}
policy = {subscriptions: [UUID, ...] or {UUID: [location, ...], ...},
          validRegions: [location, ...],
          targets: {family: [exact SKU, exact quota family], ...},  # optional
          systems: [exact SKU, ...], controls: [exact SKU, ...],  # optional
          allowTargetOnly: bool}  # optional, defaults to False
observations = {location: {
    item: int, subscription: UUID, family: str, region: location,
    observedAt: int, expiresAt: int,  # UTC epoch seconds, expiresAt exclusive
    gates: {catalog: true, quota: true, aks: true, permissions: true,
            versions: true, architecture: true, network: true,
            serviceLimits: true, inventory: true, leases: true,
            history: true, systemProfile: true, peerPlacement: true},
    mixedArchitecture: bool,
    catalog: [{name: str, vcpus: positive int, availableVcpus: positive int,
               memoryGiB: positive finite number, architecture: "x64"|"arm64",
               quotaFamily: str, maxPods: nonnegative int,
               restrictions: [str, ...]}, ...],
    eligibility: [{name: str, target: bool, system: bool, control: bool}, ...],
    failedSystems: [{name: exact SKU, disposition: "pure-capacity"}, ...],
    failedControls: [{name: exact SKU, disposition: "pure-capacity"}, ...],
    usage: [{family: str, used: nonnegative int, limit: nonnegative int}, ...]
}}
now is the caller's integer UTC epoch time. Each eligibility decision is a
separate current AKS/Linux/architecture decision for that role. A complete
catalog is scoped to the observation's region; nonempty restrictions make a
SKU ineligible. The history gate asserts complete scoped history, no unresolved
prior control quota rejection, and no other stop or uncertainty. Failure lists
assert definitive isolated capacity failures, not quota or unknown errors.
All gate and validity assertions are caller-supplied, not verified by this
module. Any missing, stale or ambiguous data raises ValueError.

All objects have exactly the specified keys, except for the explicitly optional
policy keys. Family declarations consist of letters followed by v and a
positive version number; SKU names must be Standard_<series><size>_v<version>.
All ordered lists have distinct entries (case-insensitive); subscription and
location lists and any supplied role restrictions are nonempty. Every catalog
SKU has exactly one eligibility record, and quota families are unique
case-insensitively. A non-cores quota family is required for every SKU.
Observation scope must match the claim exactly. Only regions reached during
selection require observations. Returned quota readings include used, limit,
headroom, additional peak demand and deficit. The status is proposal or
blocked; both are explicitly unverified.

This only models new clusters, with no retained-node credit, hints, pinning or
rotation. It makes no cloud calls and does not establish access, availability,
lease ownership, freshness in reality, or authorization to allocate. Results
are proposals, never execution or qualification receipts.
"""

import math
import re
from uuid import UUID

import quota
import sku


_LOCATION = re.compile(r"[a-z][a-z0-9]*")
_NAME = re.compile(r"Standard_[A-Za-z]+[1-9][0-9]*[A-Za-z]*_v[1-9][0-9]*", re.I)
_CONTROL = re.compile(r"Standard_DT?[1-9][0-9]*[a-z]*_v[1-9][0-9]*", re.I)
_GATES = ("catalog", "quota", "aks", "permissions", "versions", "architecture",
          "network", "serviceLimits", "inventory", "leases", "history", "systemProfile",
          "peerPlacement")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _keys(value, required, optional=()):
    _require(isinstance(value, dict) and set(required) <= value.keys()
             and value.keys() <= set(required) | set(optional), "missing or unexpected fields")


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value and UUID(value).int != 0
    except (ValueError, AttributeError):
        return False


def _strings(value, label, pattern=None, nonempty=False):
    _require(isinstance(value, list) and (value or not nonempty), "invalid " + label)
    _require(all(isinstance(x, str) and x and (pattern is None or pattern.fullmatch(x))
                 for x in value), "invalid " + label)
    _require(len({x.casefold() for x in value}) == len(value), "duplicate " + label)
    return value


def _policy(claim, policy):
    _keys(claim, ("item", "subscription", "family", "regions", "itemCeiling"))
    _keys(policy, ("subscriptions", "validRegions"),
          ("targets", "systems", "controls", "allowTargetOnly"))
    item, subscription, family = claim.get("item"), claim.get("subscription"), claim.get("family")
    _require(type(item) is int and item > 0 and _uuid(subscription), "invalid claim scope")
    _require(isinstance(family, str) and re.fullmatch(r"[A-Za-z]+v[1-9][0-9]*", family, re.I),
             "invalid family")
    _require(type(claim.get("itemCeiling")) is int and claim["itemCeiling"] > 0,
             "invalid item ceiling")
    regions = _strings(claim.get("regions"), "regions", _LOCATION, True)
    valid = _strings(policy.get("validRegions"), "validRegions", _LOCATION, True)
    _require(all(region in valid for region in regions), "unknown region")
    subscriptions = policy.get("subscriptions")
    if isinstance(subscriptions, list):
        _strings(subscriptions, "subscriptions", nonempty=True)
        _require(all(_uuid(s) for s in subscriptions) and subscription in subscriptions,
                 "subscription not approved")
    elif isinstance(subscriptions, dict):
        _require(subscriptions and all(_uuid(s) for s in subscriptions), "invalid subscriptions")
        for allowed in subscriptions.values():
            _strings(allowed, "subscription regions", _LOCATION, True)
            _require(all(region in valid for region in allowed), "unknown policy region")
        _require(subscription in subscriptions
                 and all(region in subscriptions[subscription] for region in regions),
                 "subscription or region not approved")
    else:
        raise ValueError("invalid subscriptions")
    for role in ("systems", "controls"):
        if role in policy:
            _strings(policy[role], role, _NAME, True)
    _require(type(policy.get("allowTargetOnly", False)) is bool, "invalid target-only policy")
    target_map = policy.get("targets")
    if "targets" in policy:
        _require(isinstance(target_map, dict) and target_map, "invalid target policy")
        _require(all(isinstance(k, str) and re.fullmatch(r"[A-Za-z]+v[1-9][0-9]*", k, re.I)
                     for k in target_map), "invalid target family")
        _require(len({k.casefold() for k in target_map}) == len(target_map), "ambiguous target policy")
        for entry in target_map.values():
            _require(isinstance(entry, list) and len(entry) == 2
                     and isinstance(entry[0], str) and _NAME.fullmatch(entry[0])
                     and isinstance(entry[1], str) and entry[1] and entry[1] == entry[1].strip()
                     and entry[1].casefold() != "cores",
                     "invalid target policy entry")
        _require(any(k.casefold() == family.casefold() for k in target_map), "family outside target policy")
    return regions


def _snapshot(claim, region, snapshot, now):
    _keys(snapshot, ("item", "subscription", "family", "region", "observedAt", "expiresAt",
                     "gates", "mixedArchitecture", "catalog", "eligibility", "failedSystems",
                     "failedControls", "usage"))
    _require(type(snapshot.get("item")) is int and snapshot["item"] == claim["item"]
             and snapshot.get("subscription") == claim["subscription"]
             and snapshot.get("family") == claim["family"] and snapshot.get("region") == region,
             "observation scope mismatch")
    start, end = snapshot.get("observedAt"), snapshot.get("expiresAt")
    _require(type(now) is int and type(start) is int and type(end) is int
             and 0 <= start <= now < end, "stale or invalid observation")
    gates = snapshot.get("gates")
    _keys(gates, _GATES)
    _require(all(gates[k] is True for k in _GATES), "missing or failed current evidence gate")
    _require(type(snapshot.get("mixedArchitecture")) is bool, "missing architecture evidence")
    catalog = snapshot.get("catalog")
    eligibility = snapshot.get("eligibility")
    _require(isinstance(catalog, list) and isinstance(eligibility, list), "missing inventory")
    rows = {}
    for row in catalog:
        _keys(row, ("name", "vcpus", "availableVcpus", "memoryGiB", "architecture",
                    "quotaFamily", "maxPods", "restrictions"))
        name, cpus, available = row.get("name"), row.get("vcpus"), row.get("availableVcpus")
        memory, arch, family, pods = (row.get("memoryGiB"), row.get("architecture"),
                                     row.get("quotaFamily"), row.get("maxPods"))
        _require(isinstance(name, str) and _NAME.fullmatch(name) and name.casefold() not in rows,
                 "invalid or duplicate catalog SKU")
        _require(type(cpus) is int and cpus > 0 and type(available) is int and 0 < available <= cpus
                 and (type(memory) is int or (type(memory) is float and math.isfinite(memory)))
                 and memory > 0
                 and arch in ("x64", "arm64") and isinstance(family, str) and family
                 and family == family.strip() and family.casefold() != "cores"
                 and type(pods) is int and pods >= 0, "invalid catalog capabilities")
        _strings(row.get("restrictions"), "restrictions")
        rows[name.casefold()] = dict(name=name, vcpus=cpus, availableVcpus=available,
                                     memoryGiB=memory, architecture=arch,
                                     quotaFamily=family.casefold(), maxPods=pods,
                                     restrictions=bool(row["restrictions"]))
    decisions = {}
    for entry in eligibility:
        _keys(entry, ("name", "target", "system", "control"))
        _require(isinstance(entry.get("name"), str), "invalid eligibility")
        key = entry["name"].casefold()
        _require(key in rows and key not in decisions
                 and all(type(entry.get(role)) is bool for role in ("target", "system", "control")),
                 "missing, ambiguous or invalid role eligibility")
        decisions[key] = {role: entry[role] for role in ("target", "system", "control")}
    _require(set(rows) == set(decisions), "missing SKU eligibility")
    for role in ("failedSystems", "failedControls"):
        failures = snapshot.get(role)
        _require(isinstance(failures, list), "invalid " + role)
        for failure in failures:
            _keys(failure, ("name", "disposition"))
            _require(failure["disposition"] == "pure-capacity", "unresolved failed attempt")
        _strings([failure["name"] for failure in failures], role, _NAME)
    usage = snapshot.get("usage")
    _require(isinstance(usage, list), "missing usage")
    readings = {}
    for row in usage:
        _keys(row, ("family", "used", "limit"))
        name, used, limit = row.get("family"), row.get("used"), row.get("limit")
        _require(isinstance(name, str) and name and name == name.strip()
                 and name.casefold() not in readings and type(used) is int and type(limit) is int
                 and 0 <= used <= limit, "invalid or ambiguous quota")
        readings[name.casefold()] = {"used": used, "limit": limit}
    return rows, decisions, readings


def _ordered(rows, policy_list, sort_key):
    if policy_list is not None:
        by_name = {row["name"].casefold(): row for row in rows}
        return [by_name[name.casefold()] for name in policy_list if name.casefold() in by_name]
    return sorted(rows, key=sort_key)


def _prepare(claim, policy, snapshot, region, now):
    rows, decisions, usage = _snapshot(claim, region, snapshot, now)
    usable = [row for key, row in rows.items()
              if not row["restrictions"] and row["vcpus"] == row["availableVcpus"]
              and row["vcpus"] >= 2 and row["memoryGiB"] >= 4]
    candidates = [row for row in sku.derive_target_candidates(claim["family"], usable)
                  if decisions[row["name"].casefold()]["target"]]
    target_map = policy.get("targets")
    if target_map is not None:
        expected = next(value for key, value in target_map.items()
                        if key.casefold() == claim["family"].casefold())
        candidates = [row for row in candidates if row["name"].casefold() == expected[0].casefold()
                      and row["quotaFamily"] == expected[1].casefold()]
    if not candidates:
        return None
    _require(len({(r["architecture"], r["quotaFamily"]) for r in candidates}) == 1,
             "ambiguous target architecture or quota family")
    minimum = min(row["vcpus"] for row in candidates)
    smallest = [row for row in candidates if row["vcpus"] == minimum]
    _require(len(smallest) == 1, "ambiguous smallest target")
    target = smallest[0]
    _require(target["vcpus"] * 50 <= claim["itemCeiling"], "target exceeds item ceiling")
    failed_systems = {failure["name"].casefold() for failure in snapshot["failedSystems"]}
    failed_controls = {failure["name"].casefold() for failure in snapshot["failedControls"]}
    systems = [r for r in usable if decisions[r["name"].casefold()]["system"]
               and r["name"].casefold() != target["name"].casefold()
               and r["name"].casefold() not in failed_systems and r["vcpus"] >= 4
               and r["maxPods"] >= 30 and not re.match(r"Standard_B", r["name"], re.I)
               and (r["architecture"] == target["architecture"] or snapshot["mixedArchitecture"])]
    controls = [r for r in usable if decisions[r["name"].casefold()]["control"]
                and r["name"].casefold() != target["name"].casefold()
                and r["name"].casefold() not in failed_controls and _CONTROL.fullmatch(r["name"])
                and r["vcpus"] == target["vcpus"] and r["architecture"] == target["architecture"]]
    systems = _ordered(systems, policy.get("systems"),
                       lambda r: (r["vcpus"], r["architecture"] != target["architecture"],
                                  r["name"].casefold()))
    controls = _ordered(controls, policy.get("controls"), lambda r: r["name"].casefold())
    return target, systems, controls, usage


def _quota(target, system, control, item_ceiling, usage):
    families = {target["quotaFamily"], system["quotaFamily"]}
    if control:
        families.add(control["quotaFamily"])
    result = quota.evaluate(target, system, control, item_ceiling, usage)
    _require(sum(usage[family]["used"] for family in families) <= usage["cores"]["used"],
             "inconsistent regional and family usage")
    for reading in result["readings"].values():
        reading["headroom"] = reading["limit"] - reading["used"]
    return result


def plan(claim, policy, observations, now):
    """Return a deterministic unverified proposal, or raise ValueError on uncertainty."""
    regions = _policy(claim, policy)
    _require(isinstance(observations, dict) and observations.keys() <= set(regions),
             "missing or out-of-scope observations")
    _require(type(now) is int and now >= 0, "invalid current time")
    prepared, rejected = [], []
    for region in regions:
        choice = _prepare(claim, policy, observations.get(region), region, now)
        if choice is None:
            continue
        target, systems, controls, usage = choice
        prepared.append((region, choice))
        for control in controls:
            for system in systems:
                result = _quota(target, system, control, claim["itemCeiling"], usage)
                if result["fits"]:
                    return _result(claim, region, target, system, control, result, rejected)
                rejected.append({"region": region, "system": system["name"],
                                 "control": control["name"], "quota": result})
    if policy.get("allowTargetOnly", False):
        for region, (target, systems, _, usage) in prepared:
            for system in systems:
                result = _quota(target, system, None, claim["itemCeiling"], usage)
                if result["fits"]:
                    return _result(claim, region, target, system, None, result, rejected)
                rejected.append({"region": region, "system": system["name"],
                                 "control": None, "quota": result})
    return {"kind": "offline-plan-unverified", "status": "blocked",
            "reason": "no eligible combined fit", "rejected": rejected}


def _result(claim, region, target, system, control, result, rejected):
    return {
        "kind": "offline-plan-unverified", "status": "proposal",
        "item": claim["item"], "subscription": claim["subscription"], "family": claim["family"],
        "region": region, "target": target["name"], "system": system["name"],
        "control": control["name"] if control else None,
        "mode": "paired" if control else "target-only", "rounds": 3,
        "pinned": {"target": target["name"], "vcpus": target["vcpus"],
                   "architecture": target["architecture"], "quotaFamily": target["quotaFamily"]},
        "quota": result, "rejected": rejected,
    }
