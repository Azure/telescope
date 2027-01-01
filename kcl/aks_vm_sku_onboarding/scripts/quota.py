"""Conservative quota arithmetic for synthetic or independently obtained inventory."""


def _positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _resource(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"missing {name}")
    cpus = _positive_int(value.get("vcpus"), name + " vcpus")
    family = value.get("quotaFamily")
    if not isinstance(family, str) or not family or family == "cores":
        raise ValueError(f"invalid {name} quota family")
    return cpus, family


def evaluate(target, system, control, item_ceiling, usage):
    """Model the full peak; retained-node credits and permission checks are excluded."""
    target_cpus, target_family = _resource(target, "target")
    system_cpus, system_family = _resource(system, "system")
    _positive_int(item_ceiling, "item ceiling")
    if target_cpus * 50 > item_ceiling:
        raise ValueError("target peak exceeds per-family item ceiling")
    arms = 1 if control is None else 2
    amounts = {}
    def add(family, amount):
        amounts[family] = amounts.get(family, 0) + amount
    add(target_family, target_cpus * 50)
    if control is not None:
        control_cpus, control_family = _resource(control, "control")
        if control_cpus != target_cpus:
            raise ValueError("control must match target vCPU count")
        add(control_family, control_cpus * 50)
    system_peak = system_cpus * 3 * arms
    add(system_family, system_peak)
    max_cores = item_ceiling * arms + system_peak
    amounts["cores"] = sum(amounts.values())
    if not isinstance(usage, dict):
        raise ValueError("missing quota readings")
    readings = {}
    for family, demand in amounts.items():
        reading = usage.get(family)
        if not isinstance(reading, dict):
            raise ValueError(f"missing quota reading for {family}")
        used, limit = reading.get("used"), reading.get("limit")
        if (type(used) is not int or type(limit) is not int or used < 0
                or limit < 0 or used > limit):
            raise ValueError(f"invalid quota reading for {family}")
        readings[family] = {
            "used": used,
            "limit": limit,
            "additional": demand,
            "deficit": max(0, used + demand - limit),
        }
    return {
        "kind": "offline-arithmetic-unverified",
        "maxCores": max_cores,
        "fits": amounts["cores"] <= max_cores and all(
            reading["deficit"] == 0 for reading in readings.values()),
        "readings": readings,
    }
