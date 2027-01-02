"""Read-only paired preflight. Compute availability alone does not prove AKS support."""

import math
import re

import board
import quota
import sku


class PlanError(ValueError):
    """Planner diagnostics containing only fixed labels and numeric counts."""


def _require(ok, message):
    if not ok:
        raise PlanError(message)


def _rows(value, label):
    _require(isinstance(value, list) and all(isinstance(r, dict) for r in value),
             "invalid " + label)
    return value


def _scope(az, request, tenant):
    account = az("account", "show")
    _require(isinstance(account, dict) and account.get("state") == "Enabled"
             and board.guid(account.get("id")) == request["subscription"]
             and board.guid(account.get("tenantId")) == tenant, "Azure identity mismatch")
    # account list-locations rejects --subscription; scope the ARM read explicitly.
    url = (f"https://management.azure.com/subscriptions/{request['subscription']}"
           "/locations?api-version=2022-12-01")
    response = az("rest", "--method", "get", "--url", url)
    _require(isinstance(response, dict) and not response.get("nextLink"), "incomplete locations")
    locations = _rows(response.get("value"), "locations")
    _require(all(any(row.get("name") == region for row in locations)
                 for region in request["regions"]), "unknown Azure location")


def _supported(az, region, version):
    data = az("aks", "get-versions", "--location", region)
    _require(isinstance(data, dict), "invalid AKS versions")
    if "values" in data:
        for entry in _rows(data["values"], "AKS versions"):
            if entry.get("version") != version.rsplit(".", 1)[0]:
                continue
            patches = entry.get("patchVersions")
            _require(isinstance(patches, dict), "invalid patch versions")
            if (entry.get("isPreview") in (False, None)
                    and isinstance(patches.get(version), dict)
                    and patches[version].get("isPreview") in (False, None)):
                return True
        return False
    return any(row.get("orchestratorVersion") == version
               and row.get("orchestratorType", "Kubernetes") == "Kubernetes"
               and row.get("isPreview") in (False, None)
               for row in _rows(data.get("orchestrators"), "AKS orchestrators"))


def _catalog(az, region, approved, family):
    data = az("vm", "list-skus", "--location", region, "--all",
              "--resource-type", "virtualMachines")
    result = {}
    seen = set()
    for row in _rows(data, "SKU catalog"):
        name = row.get("name")
        if name not in approved and not sku.derive_target_candidates(family, [row]):
            continue
        _require(name not in seen, "duplicate SKU")
        seen.add(name)
        if (row.get("resourceType") != "virtualMachines"
                or not isinstance(row.get("locations"), list)
                or not any(isinstance(loc, str) and loc.lower() == region for loc in row["locations"])
                or row.get("restrictions") != []):
            continue
        caps = {}
        for cap in _rows(row.get("capabilities"), "SKU capabilities"):
            key = cap.get("name")
            _require(isinstance(key, str) and key.lower() not in caps, "ambiguous capability")
            caps[key.lower()] = cap.get("value")
        cpus = caps.get("vcpus")
        available = caps.get("vcpusavailable", cpus)
        memory = caps.get("memorygb")
        arch = caps.get("cpuarchitecturetype")
        bucket = row.get("family")
        _require(re.fullmatch("[1-9][0-9]*", str(cpus))
                 and re.fullmatch("[1-9][0-9]*", str(available))
                 and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(memory))
                 and math.isfinite(float(memory))
                 and isinstance(arch, str) and arch.lower() in ("x64", "arm64")
                 and isinstance(bucket, str) and bucket.strip() and bucket.lower() != "cores",
                 "invalid Compute SKU metadata")
        if int(cpus) == int(available) and int(cpus) >= 2 and float(memory) >= 4:
            result[name] = dict(name=name, vcpus=int(cpus), arch=arch.lower(),
                                quotaFamily=bucket.lower())
    return result


def _quota_count(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    _require(type(value) is int and value >= 0, "invalid quota count")
    return value


def _usage(az, region):
    readings = {}
    for row in _rows(az("vm", "list-usage", "--location", region), "usage"):
        name = row.get("name")
        key = name.get("value") if isinstance(name, dict) else None
        _require(isinstance(key, str) and key and key.lower() not in readings,
                 "missing or ambiguous quota name")
        readings[key.lower()] = dict(used=_quota_count(row.get("currentValue")),
                                     limit=_quota_count(row.get("limit")))
    return readings


def _regional(az, request, family, region, policy, *, pinned=False):
    if not _supported(az, region, policy["version"]):
        _require(not pinned, "AKS patch no longer available")
        return None
    approved = set(policy["systems"] + policy["controls"])
    catalog = _catalog(az, region, approved, family)
    targets = sku.derive_target_candidates(family, catalog.values())
    if not targets:
        _require(not pinned, "target no longer available")
        print(f"{region}: no unrestricted eligible target size for {family}", flush=True)
        return None
    _require(len({(r["arch"], r["quotaFamily"]) for r in targets}) == 1,
             "ambiguous target architecture or quota family")
    target = min(targets, key=lambda r: r["vcpus"])
    _require(sum(r["vcpus"] == target["vcpus"] for r in targets) == 1,
             "ambiguous smallest target")
    if target["vcpus"] * 50 > request["maxAvailableQuota"]:
        _require(not pinned, "target exceeds item quota")
        return None
    systems = [catalog[n] for n in policy["systems"] if n in catalog
               and n.lower() != target["name"].lower() and not n.lower().startswith("standard_b")
               and catalog[n]["vcpus"] >= 4 and catalog[n]["arch"] == target["arch"]]
    controls = [catalog[n] for n in policy["controls"] if n in catalog
                and re.fullmatch(r"Standard_DT?[1-9][0-9]*[a-z]*_v[1-9][0-9]*", n, re.I)
                and n.lower() != target["name"].lower()
                and catalog[n]["vcpus"] == target["vcpus"]
                and catalog[n]["arch"] == target["arch"]]
    if not systems or not controls:
        _require(not pinned, "system or control no longer eligible")
        return None
    usage = _usage(az, region)
    for system in systems:
        for control in controls:
            fit = quota.evaluate(target, system, control, request["maxAvailableQuota"], usage)
            if pinned and not fit["fits"]:
                for label, key in (("regional", "cores"), ("target", target["quotaFamily"]),
                                   ("control", control["quotaFamily"]), ("system", system["quotaFamily"])):
                    row = fit["readings"][key]
                    if row["deficit"]:
                        raise PlanError(f"{label} quota: used={row['used']} limit={row['limit']} "
                                        f"required={row['additional']} deficit={row['deficit']}")
            if fit["fits"]:
                return dict(region=region, target=target["name"], system=system["name"],
                            control=control["name"], arch=target["arch"], family=family,
                            subscription=request["subscription"], tenant=policy["tenant"],
                            version=policy["version"], maxCores=fit["maxCores"],
                            resources=[target, system, control])
    return None


def select(az, request, family, policy):
    """Return the first full paired fit; never treat a failed read as a deficit."""
    _require(family.lower() in {f.lower() for f in request["skuFamilies"]}, "undeclared family")
    _require(request["subscription"] == board.ONBOARDING_SUBSCRIPTION, "subscription mismatch")
    for role in ("systems", "controls"):
        names = policy.get(role)
        _require(isinstance(names, list) and names
                 and all(isinstance(n, str) and n.startswith("Standard_") for n in names)
                 and len({n.lower() for n in names}) == len(names), "invalid " + role)
    _require(isinstance(policy.get("version"), str)
             and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", policy["version"]),
             "expected exact Kubernetes patch")
    tenant = board.guid(policy.get("tenant"))
    _scope(az, request, tenant)
    for region in request["regions"]:
        plan = _regional(az, request, family, region, dict(policy, tenant=tenant))
        if plan:
            return plan
    raise ValueError("no approved paired fit within quota and peak limits")


def recheck(az, request, plan):
    """Revalidate a trusted select result in place, with no retained-node credits."""
    _require(request["subscription"] == plan["subscription"]
             and plan["region"] in request["regions"]
             and plan["family"].lower() in {f.lower() for f in request["skuFamilies"]},
             "plan outside request")
    _scope(az, request, plan["tenant"])
    pinned = dict(systems=[plan["system"]],
                  controls=[plan["control"]], tenant=plan["tenant"],
                  version=plan["version"])
    fresh = _regional(az, request, plan["family"], plan["region"], pinned, pinned=True)
    _require(fresh == plan, "pinned plan changed or insufficient quota")
    return True
