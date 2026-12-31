"""Prepare one offline, unverified ADO comment; never post or authenticate it.

Schema: Report(item_id, run_id, date, pipeline_url, families) contains one or
more Family(family, region, target, system, control, pairs). Each family has
zero to three Pair(outcome, elapsed_seconds, target_phases, control_phases,
cleanup). Phase tuples have exactly five Status values in PHASES order.
Missing elapsed time is None; omitted pairs and unknown statuses are not proof.
All status values are caller reports, not independently checked observations.
The date is a canonical YYYY-MM-DD string; IDs are positive integers. The URL
must be the canonical dev.azure.com build-results URL for this exact run ID.
No scheduling, four-hour enforcement, execution, proof verification or posting
is performed. In particular, "reported success" never means qualification.
"""

from dataclasses import dataclass
from datetime import date
from enum import Enum
from html import escape
import re
from urllib.parse import urlsplit


PHASES = (
    "Scale 0 to 1",
    "Single pod Ready",
    "Scale 1 to 50",
    "49 new pods Ready",
    "Scale 50 to 0",
)
LIMIT_SECONDS = 4 * 60 * 60
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_URL = re.compile(
    r"https://dev\.azure\.com/[A-Za-z0-9._~-]+/[A-Za-z0-9._~-]+"
    r"/_build/results\?buildId=([1-9][0-9]*)\Z",
    re.ASCII,
)


class Status(Enum):
    SUCCESS = "reported success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    INCOMPLETE = "incomplete"
    NOT_RUN = "not run"
    UNKNOWN = "unknown"


class Cleanup(Enum):
    REPORTED_COMPLETE = "reported complete"
    FAILED = "failed"
    INCOMPLETE = "incomplete"
    NOT_RUN = "not run"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Pair:
    outcome: Status
    elapsed_seconds: int | None
    target_phases: tuple[Status, ...]
    control_phases: tuple[Status, ...] | None
    cleanup: Cleanup


@dataclass(frozen=True)
class Family:
    family: str
    region: str | None
    target: str | None
    system: str | None
    control: str | None
    pairs: tuple[Pair, ...]


@dataclass(frozen=True)
class Report:
    item_id: int
    run_id: int
    date: str
    pipeline_url: str
    families: tuple[Family, ...]


def _validate(report):
    if not isinstance(report, Report):
        raise ValueError("expected Report")
    if any(type(value) is not int or value <= 0 for value in (report.item_id, report.run_id)):
        raise ValueError("item_id and run_id must be positive integers")
    try:
        if type(report.date) is not str or date.fromisoformat(report.date).isoformat() != report.date:
            raise ValueError
    except ValueError:
        raise ValueError("date must be YYYY-MM-DD") from None
    url = report.pipeline_url
    if type(url) is not str or not (match := _URL.fullmatch(url)):
        raise ValueError("invalid pipeline URL")
    parsed = urlsplit(url)
    if (parsed.hostname != "dev.azure.com" or match.group(1) != str(report.run_id)
            or any(segment in (".", "..") for segment in parsed.path.split("/"))):
        raise ValueError("pipeline URL must reference this run")
    if type(report.families) is not tuple or not report.families:
        raise ValueError("families must be a nonempty tuple")
    seen = set()
    for family in report.families:
        if not isinstance(family, Family):
            raise ValueError("expected Family")
        if type(family.family) is not str or not _NAME.fullmatch(family.family):
            raise ValueError("invalid family")
        for value in (family.region, family.target, family.system, family.control):
            if value is not None and (type(value) is not str or not _NAME.fullmatch(value)):
                raise ValueError("invalid family, region, or SKU name")
        key = family.family.casefold()
        if key in seen:
            raise ValueError("duplicate family")
        seen.add(key)
        if type(family.pairs) is not tuple or len(family.pairs) > 3:
            raise ValueError("pairs must be a tuple of at most three")
        if family.pairs and any(value is None for value in (family.region, family.target, family.system)):
            raise ValueError("reported attempts require region, target and system")
        for pair in family.pairs:
            if not isinstance(pair, Pair) or not isinstance(pair.outcome, Status) or not isinstance(pair.cleanup, Cleanup):
                raise ValueError("invalid pair outcome or cleanup")
            if pair.elapsed_seconds is not None and (type(pair.elapsed_seconds) is not int or pair.elapsed_seconds < 0):
                raise ValueError("elapsed_seconds must be a nonnegative integer or None")
            if (family.control is None) != (pair.control_phases is None):
                raise ValueError("control phases must match the selected control")
            for phases in (pair.target_phases,) + (() if pair.control_phases is None else (pair.control_phases,)):
                if type(phases) is not tuple or len(phases) != len(PHASES) or any(
                    not isinstance(status, Status) for status in phases
                ):
                    raise ValueError("each arm requires five Status values")
            if pair.outcome is Status.SUCCESS and (
                pair.elapsed_seconds is None or pair.elapsed_seconds > LIMIT_SECONDS
                or any(status is not Status.SUCCESS
                       for status in pair.target_phases + (pair.control_phases or ()))
            ):
                raise ValueError("reported pair success requires both complete arms within the limit")


def prepare_comment(report: Report) -> str:
    """Return deterministic HTML for human review, with no side effects."""
    _validate(report)
    esc = lambda value: escape(str(value), quote=True)
    parts = [
        "<p>AKS SKU daily result — evidence and cleanup are unverified; "
        "caller-reported outcomes are not qualification.</p>",
        f"<p>Item: {esc(report.item_id)}; run: {esc(report.run_id)}; date: {esc(report.date)}; "
        f'pipeline: <a href="{esc(report.pipeline_url)}">{esc(report.pipeline_url)}</a></p>',
        f"<p>aks-sku-daily:{esc(report.item_id)}:run:{esc(report.run_id)}</p>",
    ]
    for family in report.families:
        parts.append(
            f"<p>Family: {esc(family.family)}; region: {esc(family.region or 'unknown')}; "
            f"target: {esc(family.target or 'unknown')}; system: {esc(family.system or 'unknown')}; "
            f"control: {esc(family.control or 'not supplied')}</p>"
        )
        for index in range(3):
            if index >= len(family.pairs):
                parts.append(f"<p>Pair {index + 1}: not supplied (unrun or unknown).</p>")
                continue
            pair = family.pairs[index]
            elapsed = "unknown" if pair.elapsed_seconds is None else f"{pair.elapsed_seconds} seconds"
            limit = (
                "unknown" if pair.elapsed_seconds is None else
                "exceeded" if pair.elapsed_seconds > LIMIT_SECONDS else "not exceeded"
            )
            outcome = ("reported target-only success" if pair.outcome is Status.SUCCESS and family.control is None
                       else pair.outcome.value)
            parts.append(
                f"<p>Pair {index + 1}: {esc(outcome)}; elapsed: {esc(elapsed)}; "
                f"4-hour limit: {esc(limit)}; cleanup: {esc(pair.cleanup.value)} (unverified).</p>"
            )
            parts.append("<ul>")
            controls = pair.control_phases or (None,) * len(PHASES)
            for phase, target, control in zip(PHASES, pair.target_phases, controls):
                parts.append(
                    f"<li>{esc(phase)}: target {esc(target.value)}; "
                    f"control {esc(control.value if control else 'not supplied')}</li>"
                )
            parts.append("</ul>")
    return "".join(parts)


def from_dict(value):
    """Parse a JSON-shaped result into a report without attesting its contents."""
    def fields(obj, keys):
        if not isinstance(obj, dict) or set(obj) != set(keys):
            raise ValueError("invalid report fields")
        return obj

    def enum(member, enum_type):
        if not isinstance(member, str):
            raise ValueError("invalid report status")
        try:
            return enum_type[member.upper()]
        except KeyError as exc:
            raise ValueError("invalid report status") from exc

    value = fields(value, ("item_id", "run_id", "date", "pipeline_url", "families"))
    if not isinstance(value["families"], list):
        raise ValueError("invalid family list")
    families = []
    for family in value["families"]:
        family = fields(family, ("family", "region", "target", "system", "control", "pairs"))
        if not isinstance(family["pairs"], list):
            raise ValueError("invalid pair list")
        pairs = []
        for pair in family["pairs"]:
            pair = fields(pair, ("outcome", "elapsed_seconds", "target_phases", "control_phases", "cleanup"))
            target, control = pair["target_phases"], pair["control_phases"]
            if not isinstance(target, list) or (control is not None and not isinstance(control, list)):
                raise ValueError("invalid phase list")
            pairs.append(Pair(enum(pair["outcome"], Status), pair["elapsed_seconds"],
                              tuple(enum(x, Status) for x in target),
                              None if control is None else tuple(enum(x, Status) for x in control),
                              enum(pair["cleanup"], Cleanup)))
        families.append(Family(family["family"], family["region"], family["target"],
                               family["system"], family["control"], tuple(pairs)))
    result = Report(value["item_id"], value["run_id"], value["date"], value["pipeline_url"], tuple(families))
    _validate(result)
    return result
