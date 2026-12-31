"""Check captured cleanup audit structure without asserting cloud state."""

from datetime import datetime

from board import guid


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("invalid audit timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid audit timestamp") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("audit timestamp must include a timezone")
    return result


def check_absence(subscription, expected_groups, observations):
    """Validate two captured observations per group, without trusting them as live proof."""
    subscription = guid(subscription)
    if (not isinstance(expected_groups, list) or not expected_groups
            or any(not isinstance(group, str) or not group for group in expected_groups)
            or len(set(expected_groups)) != len(expected_groups)):
        raise ValueError("invalid expected groups")
    if not isinstance(observations, list):
        raise ValueError("missing observations")
    grouped = {group: [] for group in expected_groups}
    for row in observations:
        if not isinstance(row, dict) or row.get("group") not in grouped:
            raise ValueError("observation outside scope")
        if (row.get("subscription") != subscription or row.get("exists") is not False
                or row.get("showError") != "ResourceGroupNotFound"
                or row.get("showErrorGroup") != row["group"]):
            raise ValueError("incomplete or inconsistent absence observation")
        grouped[row["group"]].append(_instant(row.get("time")))
    for times in grouped.values():
        if len(times) != 2 or (times[1] - times[0]).total_seconds() < 15:
            raise ValueError("two ordered observations at least 15 seconds apart required")
    return {"kind": "offline-audit-structure-unverified", "groups": len(grouped)}
