"""Replay locally supplied receipts; callers must independently verify every receipt."""

import math
import statistics

STEPS = ("Scale 0 to 1", "Single pod Ready", "Scale 1 to 50", "49 new pods Ready", "Scale 50 to 0")
COUNTED = {"conflict", "read-transport", "unfamiliar"}
TERMINAL = {"quota", "pure-capacity"}


def _passing(arm):
    if arm.get("status") != "pass":
        return False
    seconds = arm.get("seconds")
    if (arm.get("clean") is not True or not isinstance(arm.get("proof"), str)
            or not arm["proof"] or arm.get("nodes") != [1, 50, 0]
            or arm.get("pods") != [1, 50] or not isinstance(seconds, list) or len(seconds) != 5):
        raise ValueError("invalid passing receipt")
    for i, value in enumerate(seconds):
        if value is None and i in (1, 3):
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid duration")
    return True


def _summary(samples):
    values = [value for value in samples if value is not None]
    return {
        "meanSeconds": statistics.mean(values) if values else None,
        "sampleSdSeconds": statistics.stdev(values) if len(values) >= 2 else None,
        "n": len(values),
        "censored": len(samples) - len(values),
    }


def replay(item, baseline, attempts, starting_streak=0):
    """Return a replay report, not proof of actual allocation or cleanup."""
    if type(item) is not int or item <= 0 or not isinstance(baseline, dict) or baseline.get("item") != item:
        raise ValueError("invalid baseline scope")
    if type(starting_streak) is not int or not 0 <= starting_streak < 3:
        raise ValueError("invalid starting streak")
    required = {"item", "family", "subscription", "region", "target", "system", "control", "generation", "settings"}
    if (not required <= baseline.keys() or not isinstance(attempts, list) or len(attempts) > 3
            or any(not isinstance(baseline[key], str) or not baseline[key]
                   for key in ("family", "subscription", "region", "target", "system"))
            or (baseline["control"] is not None
                and (not isinstance(baseline["control"], str) or not baseline["control"]))
            or type(baseline["generation"]) is not int or baseline["generation"] <= 0
            or not isinstance(baseline["settings"], dict)):
        raise ValueError("invalid replay inputs")
    roles = {"target", "control"} if baseline["control"] else {"target"}
    qualified, seen = [], set()
    streak, excluded, action = starting_streak, 0, "ready"
    for pair in attempts:
        if (not isinstance(pair, dict) or action not in ("ready", "excluded")
                or pair.get("baseline") != baseline or not isinstance(pair.get("id"), str)
                or not pair["id"] or pair["id"] in seen):
            raise ValueError("duplicate attempt, mixed baseline, or attempt after stop")
        seen.add(pair["id"])
        arms = pair.get("arms")
        if not isinstance(arms, dict) or set(arms) != roles or any(not isinstance(a, dict) for a in arms.values()):
            raise ValueError("invalid arm set")
        if any(a.get("clean") is not True or a.get("status") not in COUNTED | TERMINAL | {"pass"}
               or (a["status"] == "unfamiliar" and
                   (a.get("reconciled") is not True or not a.get("proof"))) for a in arms.values()):
            action, excluded = "stop-unverified", excluded + 1
            continue
        passed = {role for role in roles if _passing(arms[role])}
        if passed == roles:
            qualified.append(arms)
            streak = 0
            action = "complete" if len(qualified) == 3 else "ready"
        elif roles == {"target", "control"} and passed == {"target"} and arms["control"]["status"] == "pure-capacity":
            excluded += 1
            action = "rotate-control"
        else:
            excluded += 1
            streak += 1
            counted = all(arms[role]["status"] in COUNTED for role in roles - passed)
            action = "excluded" if qualified and counted and streak < 3 else "stop-excluded"
    if len(attempts) == 3 and action in ("ready", "excluded", "rotate-control"):
        action = "stop-daily-limit"
    table = []
    for i, step in enumerate(STEPS):
        row = {"step": step, "target": _summary([arms["target"]["seconds"][i] for arms in qualified])}
        row["control"] = _summary([arms["control"]["seconds"][i] for arms in qualified]) if "control" in roles else None
        table.append(row)
    return {
        "kind": "offline-replay-unverified",
        "action": action,
        "qualifyingReceipts": len(qualified),
        "excluded": excluded,
        "attempts": len(attempts),
        "streak": streak,
        "table": table,
    }
