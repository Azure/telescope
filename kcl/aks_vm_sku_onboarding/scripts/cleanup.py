"""Offline-only cleanup orchestration; this module has no Azure CLI adapter.

Construct a Scope from the explicit subscription and all planned Arms, including
expected primary/managed/cluster IDs and complete expected resource-ID sets.
simulate_cleanup takes that scope, a SimulationBackend, a SimulationJournal, a
Clock, exact-scope Authorization (or None), and a private credential directory
and filenames.  It returns Result: blocked, audit-pending, or
simulated-groups-absent.  Only the last includes two Observation objects per
group, with separate exists/show responses, UTC and monotonic times.

The backend must provide fresh, scoped, complete reads and a simulated
delete_primary; explicit not-found responses are required.  The journal's claim
must be atomic and persistent across invocations; even an uncertain claim
permanently prevents automatic resubmission.  Clock supplies monotonic seconds,
aware UTC and sleep.  All credentials are removed before simulation and again
in finally.  clear_credentials is POSIX-only and requires an exclusively
controlled private directory and ancestors.

All backend, authorization and journal objects are trusted *simulation* inputs.
Their data is not evidence of live Azure state or authorization.  A production
adapter, authenticated authorization, durable atomic journal, operation/worker
reconciliation, interruptible I/O deadlines, namespace/pool teardown and quota
verification do not exist here.  Consequently this module never returns
audit-ready and must not be connected to a live backend.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol
from uuid import UUID


class Blocked(RuntimeError):
    """A read, scope, authorization, ownership or cleanup check failed."""


def _uuid(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("UUID must be a string")
    try:
        canonical = str(UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ValueError("invalid UUID") from exc
    if value != canonical:
        raise ValueError("UUID must be canonical")
    return value


def _id(value: str) -> str:
    if (not isinstance(value, str) or not value.startswith("/")
            or value.endswith("/") or "//" in value or "\\" in value
            or any(part in ("", ".", "..") for part in value[1:].split("/"))):
        raise ValueError("invalid ARM ID")
    return value.lower()


@dataclass(frozen=True)
class Arm:
    run: str
    primary: str
    managed: str
    cluster: str
    primary_id: str
    managed_id: str
    cluster_id: str
    primary_resources: frozenset[str]
    managed_resources: frozenset[str]


@dataclass(frozen=True)
class Scope:
    subscription: str
    arms: tuple[Arm, ...]

    def __post_init__(self) -> None:
        sub = _uuid(self.subscription)
        if not isinstance(self.arms, tuple) or not self.arms:
            raise ValueError("scope needs planned arms")
        groups: set[str] = set()
        runs: set[str] = set()
        for arm in self.arms:
            if not isinstance(arm, Arm):
                raise ValueError("invalid arm")
            run = _uuid(arm.run)
            primary = "sku-probe-" + run
            managed = primary + "-nodes"
            cluster = "probe-" + UUID(run).hex[:16]
            if (arm.primary, arm.managed, arm.cluster) != (primary, managed, cluster):
                raise ValueError("names do not match the run")
            primary_id = f"/subscriptions/{sub}/resourcegroups/{primary}"
            managed_id = f"/subscriptions/{sub}/resourcegroups/{managed}"
            cluster_id = primary_id + "/providers/microsoft.containerservice/managedclusters/" + cluster
            if (_id(arm.primary_id), _id(arm.managed_id), _id(arm.cluster_id)) != (
                    primary_id, managed_id, cluster_id):
                raise ValueError("IDs do not match scope")
            if run in runs or primary in groups or managed in groups:
                raise ValueError("duplicate arm or group")
            runs.add(run)
            groups.update((primary, managed))
            for resources, prefix in ((arm.primary_resources, primary_id),
                                      (arm.managed_resources, managed_id)):
                if not isinstance(resources, frozenset):
                    raise ValueError("expected resources must be immutable")
                normalized = {_id(item) for item in resources}
                if len(normalized) != len(resources) or any(
                        not item.startswith(prefix + "/providers/") for item in normalized):
                    raise ValueError("resource ID outside expected group or duplicate")
            if cluster_id not in {_id(item) for item in arm.primary_resources}:
                raise ValueError("expected cluster ID is required")


@dataclass(frozen=True)
class Authorization:
    """Simulation input only, not a credential or real authorization decision."""
    subscription: str
    primary_ids: frozenset[str]
    action: str


@dataclass(frozen=True)
class Group:
    id: str
    run_tag: str
    state: str


@dataclass(frozen=True)
class Exists:
    subscription: str
    group: str
    value: bool


@dataclass(frozen=True)
class Show:
    subscription: str
    group: str
    value: Group | None = None
    error: str | None = None
    error_group: str | None = None


@dataclass(frozen=True)
class Resource:
    id: str
    run_tag: str
    state: str


@dataclass(frozen=True)
class Inventory:
    subscription: str
    group: str
    complete: bool
    resources: tuple[Resource, ...]


@dataclass(frozen=True)
class Cluster:
    id: str
    run_tag: str
    state: str
    managed_id: str


@dataclass(frozen=True)
class ClusterRead:
    subscription: str
    cluster_id: str
    value: Cluster | None = None
    error: str | None = None
    error_id: str | None = None


@dataclass(frozen=True)
class Pools:
    cluster_id: str
    complete: bool
    pools: tuple[Resource, ...]


@dataclass(frozen=True)
class Operations:
    resource_id: str
    complete: bool
    states: tuple[str, ...]


@dataclass(frozen=True)
class Observation:
    subscription: str
    group: str
    time: datetime
    monotonic: float
    exists: Exists
    show: Show


@dataclass(frozen=True)
class Result:
    status: str
    reason: str
    observations: tuple[Observation, ...] = ()


class SimulationBackend(Protocol):
    """Each method must perform a new simulated read, not replay a receipt."""
    def exists(self, subscription: str, group: str) -> Exists: ...
    def show(self, subscription: str, group: str) -> Show: ...
    def inventory(self, subscription: str, group: str) -> Inventory: ...
    def cluster(self, subscription: str, arm: Arm) -> ClusterRead: ...
    def pools(self, subscription: str, arm: Arm) -> Pools: ...
    def operations(self, subscription: str, resource_id: str) -> Operations: ...
    def delete_primary(self, subscription: str, group: str) -> None: ...


class SimulationJournal(Protocol):
    """claim must atomically persist before submission, and survive restarts."""
    def claimed(self, subscription: str, primary_id: str) -> bool: ...
    def claim(self, subscription: str, primary_id: str) -> bool: ...


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def utcnow(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


def _same_id(actual: str, expected: str) -> bool:
    try:
        return _id(actual) == _id(expected)
    except ValueError:
        return False


def _read_group(backend: SimulationBackend, sub: str, name: str) -> tuple[Exists, Show]:
    exists = backend.exists(sub, name)
    show = backend.show(sub, name)
    if (not isinstance(exists, Exists) or not isinstance(show, Show)
            or exists.subscription != sub or show.subscription != sub
            or exists.group != name or show.group != name or type(exists.value) is not bool):
        raise Blocked("ambiguous or out-of-scope group read")
    if exists.value:
        if not isinstance(show.value, Group) or show.error is not None or show.error_group is not None:
            raise Blocked("inconsistent group reads")
    elif (show.value is not None or show.error != "ResourceGroupNotFound"
          or show.error_group != name):
        raise Blocked("group absence not independently confirmed")
    return exists, show


def _operations(backend: SimulationBackend, sub: str, resource_id: str) -> None:
    result = backend.operations(sub, resource_id)
    if (not isinstance(result, Operations) or result.complete is not True
            or not _same_id(result.resource_id, resource_id)
            or not isinstance(result.states, tuple)
            or any(state not in ("Succeeded", "Failed", "Canceled") for state in result.states)):
        raise Blocked("unknown or nonterminal operation")


def _inventory(backend: SimulationBackend, sub: str, name: str, run: str,
               expected: frozenset[str]) -> set[str]:
    result = backend.inventory(sub, name)
    if (not isinstance(result, Inventory) or result.subscription != sub or result.group != name
            or result.complete is not True or not isinstance(result.resources, tuple)):
        raise Blocked("incomplete or out-of-scope inventory")
    allowed = {_id(item) for item in expected}
    found: set[str] = set()
    for resource in result.resources:
        if not isinstance(resource, Resource):
            raise Blocked("invalid inventory resource")
        try:
            rid = _id(resource.id)
        except ValueError as exc:
            raise Blocked("invalid inventory ID") from exc
        if (rid not in allowed or rid in found or resource.run_tag != run
                or resource.state != "Succeeded"):
            raise Blocked("foreign, duplicate or nonterminal resource")
        found.add(rid)
        _operations(backend, sub, resource.id)
    return found


def _validate_arm(backend: SimulationBackend, sub: str, arm: Arm) -> bool:
    """Read both groups, all resources, cluster, pools and operations afresh."""
    primary_exists, primary = _read_group(backend, sub, arm.primary)
    managed_exists, managed = _read_group(backend, sub, arm.managed)
    for resource_id in (arm.primary_id, arm.managed_id, *arm.primary_resources,
                        *arm.managed_resources):
        _operations(backend, sub, resource_id)
    for exists, show, expected_id in ((primary_exists, primary, arm.primary_id),
                                      (managed_exists, managed, arm.managed_id)):
        if exists.value:
            group = show.value
            if (group is None or not _same_id(group.id, expected_id)
                    or group.run_tag != arm.run or group.state != "Succeeded"):
                raise Blocked("group ownership or terminal state mismatch")
    if not primary_exists.value:
        if managed_exists.value:
            raise Blocked("managed group survives its primary")
        return False

    primary_ids = _inventory(backend, sub, arm.primary, arm.run, arm.primary_resources)
    managed_ids = (_inventory(backend, sub, arm.managed, arm.run, arm.managed_resources)
                   if managed_exists.value else set())
    cluster_read = backend.cluster(sub, arm)
    if (not isinstance(cluster_read, ClusterRead) or cluster_read.subscription != sub
            or not _same_id(cluster_read.cluster_id, arm.cluster_id)):
        raise Blocked("cluster read is incomplete or out of scope")
    cluster = cluster_read.value
    cluster_id = _id(arm.cluster_id)
    if cluster is None:
        if (cluster_read.error != "ResourceNotFound"
                or not _same_id(cluster_read.error_id, arm.cluster_id)
                or cluster_id in primary_ids or managed_exists.value or managed_ids):
            raise Blocked("cluster absence conflicts with inventory or managed group")
    else:
        if (cluster_read.error is not None or cluster_read.error_id is not None
                or not isinstance(cluster, Cluster) or not _same_id(cluster.id, arm.cluster_id)
                or cluster.run_tag != arm.run or cluster.state != "Succeeded"
                or not _same_id(cluster.managed_id, arm.managed_id)
                or cluster_id not in primary_ids or not managed_exists.value):
            raise Blocked("cluster identity, linkage or state mismatch")
        pools = backend.pools(sub, arm)
        if (not isinstance(pools, Pools) or pools.complete is not True
                or not _same_id(pools.cluster_id, arm.cluster_id)
                or not isinstance(pools.pools, tuple)):
            raise Blocked("incomplete pool read")
        seen: set[str] = set()
        allowed = {_id(item) for item in arm.primary_resources}
        for pool in pools.pools:
            if not isinstance(pool, Resource):
                raise Blocked("invalid pool")
            rid = _id(pool.id)
            if (not rid.startswith(cluster_id + "/agentpools/") or rid not in allowed
                    or rid in seen or pool.run_tag != arm.run or pool.state != "Succeeded"):
                raise Blocked("unowned or nonterminal pool")
            seen.add(rid)
            _operations(backend, sub, pool.id)
        # A complete resource inventory and pool listing must agree on pool IDs.
        inventory_pools = {rid for rid in primary_ids if rid.startswith(cluster_id + "/agentpools/")}
        if seen != inventory_pools:
            raise Blocked("pool inventory mismatch")
    return True


def _authorized(scope: Scope, authorization: Authorization | None) -> bool:
    return (isinstance(authorization, Authorization)
            and authorization.subscription == scope.subscription
            and authorization.action == "delete-primary-groups"
            and isinstance(authorization.primary_ids, frozenset)
            and authorization.primary_ids == frozenset(arm.primary_id for arm in scope.arms))


def _time(clock: Clock, previous: float | None = None) -> float:
    value = clock.monotonic()
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not float("-inf") < value < float("inf")
            or (previous is not None and value < previous)):
        raise Blocked("invalid or regressing monotonic clock")
    return float(value)


def _observe(scope: Scope, backend: SimulationBackend, clock: Clock,
             max_wait: float) -> tuple[Observation, ...]:
    started = _time(clock)
    now = started
    groups = tuple(name for arm in scope.arms for name in (arm.primary, arm.managed))
    while True:
        first: list[Observation] = []
        present = False
        for name in groups:
            exists, show = _read_group(backend, scope.subscription, name)
            now = _time(clock, now)
            instant = clock.utcnow()
            if (not isinstance(instant, datetime) or instant.tzinfo is None
                    or instant.utcoffset() != timedelta(0)):
                raise Blocked("UTC observation time is missing")
            if exists.value:
                present = True
            else:
                first.append(Observation(scope.subscription, name, instant, now, exists, show))
        if not present:
            if now - started + 15 > max_wait:
                raise Blocked("absence verification deadline")
            clock.sleep(15)
            now = _time(clock, now)
            if now - first[-1].monotonic < 15:
                raise Blocked("absence separation not met")
            second: list[Observation] = []
            for index, name in enumerate(groups):
                now = _time(clock, now)
                if now - started > max_wait:
                    raise Blocked("absence verification deadline")
                exists, show = _read_group(backend, scope.subscription, name)
                now = _time(clock, now)
                instant = clock.utcnow()
                if (not isinstance(instant, datetime) or instant.tzinfo is None
                        or instant.utcoffset() != timedelta(0)):
                    raise Blocked("UTC observation time is missing")
                if (instant - first[index].time).total_seconds() < 15:
                    raise Blocked("UTC observation separation not met")
                if exists.value:
                    raise Blocked("group reappeared during absence verification")
                second.append(Observation(scope.subscription, name, instant, now, exists, show))
            if now - started > max_wait:
                raise Blocked("absence verification deadline")
            return tuple(first + second)
        if now - started + 10 > max_wait:
            raise Blocked("groups still present at deadline")
        clock.sleep(10)
        later = _time(clock, now)
        if later - now < 10:
            raise Blocked("poll interval not met")
        now = later


def clear_credentials(directory: Path, names: tuple[str, ...]) -> None:
    """Remove only named regular single-link files from a trusted private POSIX directory.

    Caller must exclusively control the directory and its ancestors.  Symlinks,
    hard links, non-private directories and unsupported platforms fail closed.
    """
    directory = Path(directory)
    if (not directory.is_absolute() or not isinstance(names, tuple) or not names
            or len(set(names)) != len(names)
            or any(not isinstance(n, str) or n in ("", ".", "..") or "/" in n or "\\" in n
                   for n in names)):
        raise Blocked("invalid credential scope")
    if (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd
            or os.unlink not in os.supports_dir_fd):
        raise Blocked("safe credential removal unsupported")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor, flags)
    try:
        for part in directory.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise Blocked("credential directory is not private")
        present = []
        for name in names:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise Blocked("unsafe credential file")
            present.append(name)
        for name in present:
            os.unlink(name, dir_fd=fd)
        for name in names:
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise Blocked("credential remains")
    finally:
        os.close(fd)


def simulated_audit_rows(result: Result) -> list[dict[str, object]]:
    """Convert simulation observations for audit.py's *offline* structure checker.

    Neither these rows nor successful structural validation prove live state.
    """
    if not isinstance(result, Result) or result.status != "simulated-groups-absent":
        raise ValueError("completed simulation required")
    return [
        {"subscription": row.subscription, "group": row.group,
         "time": row.time.isoformat(), "exists": row.exists.value,
         "showError": row.show.error, "showErrorGroup": row.show.error_group}
        for row in result.observations
    ]


def simulate_cleanup(scope: Scope, backend: SimulationBackend, journal: SimulationJournal,
                     clock: Clock, authorization: Authorization | None,
                     credential_directory: Path, credential_names: tuple[str, ...],
                     *, max_wait: float = 2400) -> Result:
    """Simulate scoped primary deletion and two absence reads; never audit-ready.

    No retries or resubmissions are attempted, even for definitive conflicts.
    A claimed intent is observed, never submitted again.  A real atomic journal
    and all live integrations are deliberately absent.
    """
    attempted = False
    result = Result("blocked", "cleanup did not complete")
    try:
        if (not isinstance(scope, Scope) or isinstance(max_wait, bool)
                or not isinstance(max_wait, (int, float)) or not 15 <= max_wait <= 2400):
            raise Blocked("invalid scope or deadline")
        # Simulation does not need credentials; remove them before any fake mutation.
        clear_credentials(credential_directory, credential_names)
        started = _time(clock)
        last = started

        def remaining() -> float:
            nonlocal last
            last = _time(clock, last)
            left = max_wait - (last - started)
            if left < 15:
                raise Blocked("cleanup deadline leaves no time for absence verification")
            return left

        # Reconcile every unclaimed arm before any new submission.
        for arm in scope.arms:
            remaining()
            if journal.claimed(scope.subscription, arm.primary_id):
                attempted = True
                for name in (arm.primary, arm.managed):
                    exists, _ = _read_group(backend, scope.subscription, name)
                    if exists.value:
                        raise Blocked("previously claimed delete requires observation")
            else:
                _validate_arm(backend, scope.subscription, arm)
        for arm in scope.arms:
            remaining()
            if journal.claimed(scope.subscription, arm.primary_id):
                continue
            if not _validate_arm(backend, scope.subscription, arm):
                continue
            if not _authorized(scope, authorization):
                raise Blocked("explicit exact-scope authorization required")
            attempted = True
            if journal.claim(scope.subscription, arm.primary_id) is not True:
                raise Blocked("intent already claimed or could not be persisted")
            remaining()
            if not _validate_arm(backend, scope.subscription, arm):
                raise Blocked("primary disappeared after intent; do not submit")
            remaining()
            backend.delete_primary(scope.subscription, arm.primary)
        observations = _observe(scope, backend, clock, remaining())
        result = Result("simulated-groups-absent",
                        "simulation only; workers, quota, authorization and live state unverified",
                        observations)
    except Blocked as exc:
        result = Result("audit-pending" if attempted else "blocked",
                        f"simulation stopped: {exc}")
    except Exception as exc:
        result = Result("audit-pending" if attempted else "blocked",
                        f"simulation stopped: {type(exc).__name__}")
    finally:
        try:
            clear_credentials(credential_directory, credential_names)
        except Exception:
            result = Result("audit-pending" if attempted else "blocked",
                            "temporary credentials could not be safely removed")
    return result
