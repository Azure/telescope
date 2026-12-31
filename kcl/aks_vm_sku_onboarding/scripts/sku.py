"""Pure SKU-name matching; Compute listings do not establish AKS eligibility."""

import re


def sku_family(name):
    if not isinstance(name, str):
        return None
    match = re.fullmatch(r"Standard_([A-Za-z]+)([0-9]+)([A-Za-z]*)_v([0-9]+)", name, re.I)
    if match is None:
        return None
    return (match.group(1) + match.group(3) + "v" + match.group(4)).casefold()


def derive_target_candidates(family, catalog):
    if not isinstance(family, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", family):
        raise ValueError("invalid SKU family")
    family = family.casefold()
    if family == "fadv7":
        return [s for s in catalog if str(s.get("name", "")).casefold() == "standard_f2ads_v7"]
    if family == "eav7":
        family = "easv7"
    return [s for s in catalog if sku_family(s.get("name")) == family]


def plan_leg(entry):
    raise RuntimeError(
        "SKU planning is disabled: AKS eligibility, policy and quota checks are not implemented"
    )
