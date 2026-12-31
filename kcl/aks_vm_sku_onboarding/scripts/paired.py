"""Mock-only paired-round state machine. This module cannot execute a live run.

``simulate(baseline, attempts, driver, ...)`` accepts at most three predeclared
attempts. A SimulationDriver models *both* arms in one dispatch. Its methods
must be nonblocking and local; this contract is not a process supervisor.
All observations and cleanup are simulated and every result is explicitly
non-qualifying, even when the offline evidence checks succeed.

Each attempt has an ``id``, an exactly matching ``baseline``, and ``arms``
with target/control dictionaries containing ``run``, ``size``, ``arch`` and
``image_digest``. The baseline uses qualification.py's baseline fields.
No live Azure/Kubernetes adapter, credential handling, lease, or recovery is
provided. The per-call limit is not persisted across calls. Do not connect
this interface to live operations. Injected Python code is not sandboxed.
"""

from copy import deepcopy
from math import isfinite
import re
import time
from typing import Protocol

import evidence


PAIR_LIMIT = 4 * 60 * 60
MUTATION_LIMIT = 2400
READ_LIMIT = 1200
PREPARE_LIMIT = 600
POLL_INTERVAL = 3
COOLDOWN = 120
ROLES = ("target", "control")
PHASES = ("scale_1", "pod_1", "scale_50", "pod_50", "scale_0")
MUTATIONS = {"prepare", "scale_1", "scale_50", "scale_0"}


class DriverError(Exception):
    """Expected driver error. Unexpected exceptions are propagated."""


class EvidenceError(DriverError):
    """The supplied simulated observations are incomplete or inconsistent."""


class Interrupted(DriverError):
    """Interrupted paired work, including any independently completed arm."""

    def __init__(self, message, partial=None):
        super().__init__(message)
        self.partial = partial or {}


class DeadlineExceeded(Interrupted):
    """A phase or the common pair deadline expired."""


class Cancelled(Interrupted):
    """The caller requested cancellation."""


class ArmAborted(Interrupted):
    """An arm failed before the other arm completed."""


class SimulationDriver(Protocol):
    """Nonblocking, in-memory simulation interface; never implement live I/O.

    start_pair(phase, attempt, remaining) returns an opaque handle after
    dispatching both arms. poll_pair(handle) returns None while pending, or
    a mapping of one or both roles to outcome dictionaries:
    {outcome: ok/failed/uncertain, evidence, error}. Identical completed
    results may be repeated. cancel_pair(handle) requests cancellation.
    reconcile(arm) returns
    scoped terminal/ownership observations; cleanup(arm) returns a fresh
    scoped post-cleanup snapshot. All methods must return promptly. Failures
    should raise DriverError, not pretend that an operation succeeded.

    The simulated evidence shapes are exercised by tests/test_paired.py:
    preflight contains the pinned baseline and idle/quota observations;
    prepare contains the pool, namespace and peer objects; scale snapshots
    contain pool/nodes, ARM success and observation timestamps; pod snapshots
    additionally contain VMSS, nodes, pods, UID logs and first-seen timings.
    Reconciliation and cleanup return scoped observations, not attestations.
    """

    def start_pair(self, phase, attempt, remaining): ...
    def poll_pair(self, handle): ...
    def cancel_pair(self, handle): ...
    def reconcile(self, arm): ...
    def cleanup(self, arm): ...


def _require(condition, message):
    if not condition:
        raise EvidenceError(message)


def _uuid(value):
    try:
        return evidence.uid(value)
    except (ValueError, TypeError) as exc:
        raise EvidenceError(str(exc)) from exc


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


def _validate_inputs(baseline, attempts):
    required = {"item", "family", "subscription", "region", "target", "system",
                "control", "generation", "settings"}
    if (not isinstance(baseline, dict) or set(baseline) != required
            or type(baseline["item"]) is not int or baseline["item"] <= 0
            or type(baseline["generation"]) is not int or baseline["generation"] <= 0
            or not isinstance(baseline["settings"], dict)
            or any(not isinstance(baseline[k], str) or not baseline[k]
                   for k in ("family", "subscription", "region", "target", "system", "control"))
            or baseline["target"].casefold() == baseline["control"].casefold()):
        raise ValueError("invalid paired baseline")
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= 3:
        raise ValueError("one to three attempts required")
    ids, runs = set(), set()
    for attempt in attempts:
        if (not isinstance(attempt, dict) or set(attempt) != {"id", "baseline", "arms"}
                or attempt["baseline"] != baseline
                or not isinstance(attempt["id"], str) or not attempt["id"]
                or attempt["id"] in ids or not isinstance(attempt["arms"], dict)
                or set(attempt["arms"]) != set(ROLES)):
            raise ValueError("invalid attempt, duplicate ID, or changed baseline")
        ids.add(attempt["id"])
        for role in ROLES:
            arm = attempt["arms"][role]
            if (not isinstance(arm, dict)
                    or set(arm) != {"run", "size", "arch", "image_digest"}
                    or arm["size"] != baseline[role]
                    or arm["arch"] not in ("x64", "arm64")
                    or not isinstance(arm["image_digest"], str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", arm["image_digest"])):
                raise ValueError("invalid arm scope")
            try:
                run = _uuid(arm["run"])
            except EvidenceError as exc:
                raise ValueError("invalid run ID") from exc
            if run in runs:
                raise ValueError("run IDs must be unique")
            runs.add(run)
        if (attempt["arms"]["target"]["arch"] != attempt["arms"]["control"]["arch"]
                or attempt["arms"]["target"]["image_digest"] != attempt["arms"]["control"]["image_digest"]):
            raise ValueError("arm architecture and probe digest must match")


def _pool(snapshot, arm):
    pool = snapshot.get("pool")
    _require(isinstance(pool, dict), "missing pool")
    _require(pool.get("run") == arm["run"] and pool.get("size") == arm["size"]
             and pool.get("mode") == "User" and pool.get("autoscaling") is False
             and pool.get("disk") == "Managed" and pool.get("os") == "Ubuntu"
             and isinstance(pool.get("id"), str) and pool["id"].startswith("/subscriptions/"),
             "pool identity or settings mismatch")


def _vmss(snapshot, arm):
    vmsses = snapshot.get("vmsses")
    _require(isinstance(vmsses, list) and len(vmsses) == 1, "expected exactly one probe VMSS")
    vmss = vmsses[0]
    _require(isinstance(vmss, dict) and vmss.get("run") == arm["run"]
             and vmss.get("size") == arm["size"] and vmss.get("pool") == "probe"
             and vmss.get("disk") == "Managed" and isinstance(vmss.get("image"), str)
             and bool(vmss["image"]), "VMSS identity or image mismatch")
    identifier = vmss.get("id")
    _require(isinstance(identifier, str) and re.fullmatch(
        r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Compute/"
        r"virtualMachineScaleSets/[^/]+", identifier, re.I) is not None, "invalid VMSS ID")
    return identifier


def _nodes(snapshot, arm, count):
    nodes = snapshot.get("nodes")
    _require(isinstance(nodes, list) and len(nodes) == count, "incorrect node count")
    names, ids, boots, providers = set(), set(), set(), set()
    for node in nodes:
        _require(isinstance(node, dict), "invalid node")
        meta, info = node.get("metadata", {}), node.get("status", {}).get("nodeInfo", {})
        labels = meta.get("labels", {})
        name, provider = meta.get("name"), node.get("spec", {}).get("providerID")
        _require(evidence.ready(node) and isinstance(name, str) and name
                 and labels.get("kubernetes.azure.com/agentpool") == "probe"
                 and str(labels.get("node.kubernetes.io/instance-type", "")).casefold()
                 == arm["size"].casefold()
                 and info.get("architecture") == {"x64": "amd64", "arm64": "arm64"}[arm["arch"]]
                 and isinstance(provider, str) and provider.startswith("azure:///subscriptions/"),
                 "invalid node readiness or identity")
        names.add(name)
        ids.add(_uuid(meta.get("uid")))
        boots.add(_uuid(info.get("bootID")))
        providers.add(provider.lower())
    _require(all(len(group) == count for group in (names, ids, boots, providers)),
             "duplicate node identity")
    return {(node["metadata"]["name"], node["metadata"]["uid"].lower(),
             node["status"]["nodeInfo"]["bootID"].lower(),
             node["spec"]["providerID"].lower()) for node in nodes}


def _peer(snapshot):
    try:
        peer = evidence.verify_peer(snapshot["peer_node"], snapshot["peer_pod"],
                                    snapshot["service"], snapshot["endpoints"])
        deployment = snapshot["deployment"]
        spec, status = deployment["spec"], deployment["status"]
        generation = deployment["metadata"]["generation"]
        _require(type(generation) is int and generation > 0
                 and status.get("observedGeneration") == generation
                 and spec.get("replicas") == 1 and status.get("readyReplicas") == 1,
                 "peer deployment not current or ready")
        return peer
    except (KeyError, TypeError, ValueError) as exc:
        raise EvidenceError("invalid peer proof: " + str(exc)) from exc


def _pod_timing(snapshot, new_uids, started, ended):
    observations = snapshot.get("timing")
    _require(isinstance(observations, dict) and set(observations) == new_uids,
             "missing or extra pod timing")
    seen, ready, censored = [], [], False
    for entry in observations.values():
        _require(isinstance(entry, dict) and type(entry.get("ready_on_first")) is bool,
                 "invalid pod timing")
        first, last = entry.get("first_seen"), entry.get("first_ready")
        _require(_finite(first) and _finite(last) and started <= first <= last <= ended,
                 "pod timing outside phase")
        _require(entry["ready_on_first"] or first < last,
                 "uncensored pod must be observed before Ready")
        seen.append(first)
        ready.append(last)
        censored |= entry["ready_on_first"]
    return None if censored else max(ready) - min(seen)


def _check_phase(phase, snapshot, arm, state, started, ended):
    _require(isinstance(snapshot, dict), "missing observation")
    _pool(snapshot, arm)
    if phase == "prepare":
        _require(snapshot["pool"].get("count") == 0 and snapshot.get("nodes") == []
                 and snapshot.get("pods") == [] and snapshot.get("namespace_absent_before") is True,
                 "initial state is not empty")
        state["namespace_uid"] = _uuid(snapshot.get("namespace_uid"))
        state["peer"] = _peer(snapshot)
        return None
    if phase in ("scale_1", "scale_50", "scale_0"):
        count = {"scale_1": 1, "scale_50": 50, "scale_0": 0}[phase]
        succeeded, observed = snapshot.get("arm_succeeded_at"), snapshot.get("nodes_observed_at")
        _require(snapshot.get("arm_succeeded") is True
                 and _finite(succeeded) and _finite(observed)
                 and started <= succeeded <= observed <= ended
                 and observed - succeeded <= READ_LIMIT, "missing or late ARM/node proof")
        _require(type(snapshot["pool"].get("count")) is int
                 and snapshot["pool"]["count"] == count, "wrong pool count")
        nodes = _nodes(snapshot, arm, count)
        if count == 50:
            _require(state["nodes_1"] <= nodes, "original node was replaced")
        if count:
            state["nodes_" + str(count)] = nodes
        if count == 0:
            _require(snapshot.get("pods") == [], "probe pods remain")
        return succeeded - started
    count = 1 if phase == "pod_1" else 50
    _require(type(snapshot["pool"].get("count")) is int
             and snapshot["pool"]["count"] == count, "wrong pool count")
    _require(_nodes(snapshot, arm, count) == state["nodes_" + str(count)],
             "node identity changed during pod phase")
    vmss = _vmss(snapshot, arm)
    scope = dict(count=count, run=arm["run"], size=arm["size"], arch=arm["arch"],
                 image_digest=arm["image_digest"], peer=state["peer"], vmss=vmss)
    if count == 50:
        scope["single"] = state["single"]
    try:
        rows = evidence.verify_pod_phase(scope, snapshot["nodes"], snapshot["pods"], snapshot["logs"])
    except (KeyError, TypeError, ValueError) as exc:
        raise EvidenceError("pod proof rejected: " + str(exc)) from exc
    uids = {row["pod"] for row in rows}
    new = uids if count == 1 else uids - {state["single"]}
    _require(len(new) == (1 if count == 1 else 49), "incorrect new pod identities")
    duration = _pod_timing(snapshot, new, started, ended)
    if count == 1:
        state["single"] = next(iter(uids))
    return duration


def _cleanup_ok(snapshot, arm, namespace_uid):
    _require(isinstance(snapshot, dict) and snapshot.get("run") == arm["run"]
             and snapshot.get("namespace_uid") == namespace_uid
             and snapshot.get("namespace_absent") is True
             and snapshot.get("pool_absent") is True
             and snapshot.get("probe_vmsses") == []
             and snapshot.get("credentials_absent") is True
             and snapshot.get("only_system_pool") is True
             and type(snapshot.get("system_count")) is int
             and 1 <= snapshot["system_count"] <= 3
             and snapshot.get("system_healthy") is True, "cleanup proof incomplete")


def _cleanup_one(driver, arm, state):
    try:
        reconciliation = driver.reconcile(deepcopy(arm))
        _require(isinstance(reconciliation, dict) and reconciliation.get("run") == arm["run"]
                 and reconciliation.get("terminal") is True
                 and reconciliation.get("owned") is True
                 and reconciliation.get("no_active_operations") is True,
                 "reconciliation or ownership not proven")
        snapshot = driver.cleanup(deepcopy(arm))
        _cleanup_ok(snapshot, arm, state.get("namespace_uid"))
        return {"status": "simulated-verified"}
    except DriverError as exc:
        return {"status": "unverified", "error": str(exc)}


def _clock(clock, previous):
    now = clock()
    if not _finite(now) or now < previous:
        raise RuntimeError("invalid or backwards monotonic clock")
    return now


def _dispatch(driver, phase, attempt, pair_end, clock, sleep, cancelled, last):
    started = _clock(clock, last)
    if cancelled():
        raise Cancelled("cancelled before dispatch")
    if started >= pair_end:
        raise DeadlineExceeded("pair deadline before dispatch")
    limit = PREPARE_LIMIT if phase == "prepare" else (
        MUTATION_LIMIT if phase in MUTATIONS else READ_LIMIT)
    end = min(pair_end, started + limit)
    handle = None
    complete = False
    last_check = started
    partial = {}
    try:
        handle = driver.start_pair(phase, deepcopy(attempt), end - started)
        while True:
            now = _clock(clock, last_check)
            if cancelled():
                raise Cancelled("cancelled during " + phase, partial)
            if now >= end:
                raise DeadlineExceeded("deadline during " + phase, partial)
            result = driver.poll_pair(handle)
            now = _clock(clock, now)
            last_check = now
            if result is not None:
                _require(isinstance(result, dict) and bool(result)
                         and set(result) <= set(ROLES), "invalid partial completion")
                for role, response in result.items():
                    _require(isinstance(response, dict) and response.get("outcome") in
                             ("ok", "failed", "uncertain"), "invalid operation outcome")
                    _require(role not in partial or partial[role] == response,
                             "completed arm outcome changed")
                    partial[role] = deepcopy(response)
            if cancelled():
                raise Cancelled("cancelled during " + phase, partial)
            if now >= end:
                raise DeadlineExceeded("deadline during " + phase, partial)
            if len(partial) == len(ROLES):
                complete = True
                return partial, started, now
            if any(row["outcome"] != "ok" for row in partial.values()):
                raise ArmAborted("arm failed before paired completion", partial)
            sleep(min(POLL_INTERVAL, end - now))
    finally:
        if handle is not None and not complete:
            driver.cancel_pair(handle)


def simulate(baseline, attempts, driver: SimulationDriver, *, clock=time.monotonic,
             sleep=time.sleep, cancelled=lambda: False):
    """Exercise the paired protocol locally; never return a real passing receipt."""
    _validate_inputs(baseline, attempts)
    baseline, attempts = deepcopy(baseline), deepcopy(attempts)
    result = {"kind": "simulation-only-non-qualifying", "baseline": baseline,
              "attempts": [], "status": "incomplete"}
    previous_end = None
    for attempt in attempts:
        if previous_end is not None:
            last_cooldown = previous_end
            while True:
                now = _clock(clock, last_cooldown)
                last_cooldown = now
                if cancelled():
                    result["status"] = "cancelled"
                    return result
                if now - previous_end >= COOLDOWN:
                    break
                sleep(min(POLL_INTERVAL, COOLDOWN - (now - previous_end)))
        start = clock() if previous_end is None else _clock(clock, last_cooldown)
        if not _finite(start):
            raise RuntimeError("invalid monotonic clock")
        pair_end = start + PAIR_LIMIT
        states = {role: {} for role in ROLES}
        record = {"id": attempt["id"], "status": "incomplete",
                  "arms": {role: {"phases": {phase: "not-run" for phase in PHASES},
                                  "seconds": [None] * 5, "observations": {},
                                  "cleanup": None} for role in ROLES}}
        result["attempts"].append(record)
        failure = None
        last = start
        try:
            for phase in ("preflight", "prepare") + PHASES:
                if phase in PHASES:
                    for role in ROLES:
                        record["arms"][role]["phases"][phase] = "incomplete"
                try:
                    observations, begun, ended = _dispatch(
                        driver, phase, attempt, pair_end, clock, sleep, cancelled, last)
                    last = ended
                    _require(isinstance(observations, dict) and set(observations) == set(ROLES),
                             "missing paired completion")
                    phase_failed = False
                    checked = ended
                    for role in ROLES:
                        response = observations[role]
                        record["arms"][role]["observations"][phase] = deepcopy(response)
                        try:
                            _require(isinstance(response, dict) and response.get("outcome") in
                                     ("ok", "failed", "uncertain"), "invalid operation outcome")
                            if response["outcome"] != "ok":
                                phase_failed = True
                                if response["outcome"] == "uncertain":
                                    record["status"] = "uncertain"
                                elif record["status"] == "incomplete":
                                    record["status"] = "failed"
                                if phase in PHASES:
                                    record["arms"][role]["phases"][phase] = response["outcome"]
                                failure = response["outcome"] + ": " + str(response.get("error", "unspecified"))
                                continue
                            snapshot = response.get("evidence")
                            if phase == "preflight":
                                _require(isinstance(snapshot, dict) and snapshot.get("baseline") == baseline
                                         and snapshot.get("idle") is True
                                         and snapshot.get("only_system_pool") is True
                                         and snapshot.get("namespace_absent") is True
                                         and snapshot.get("probe_vmsses") == []
                                         and snapshot.get("combined_quota_fit") is True,
                                         "preflight not proven")
                            else:
                                duration = _check_phase(phase, snapshot, attempt["arms"][role],
                                                        states[role], begun, ended)
                                if phase in PHASES:
                                    record["arms"][role]["phases"][phase] = "simulated-verified"
                                    record["arms"][role]["seconds"][PHASES.index(phase)] = duration
                        except EvidenceError as exc:
                            phase_failed = True
                            if record["status"] == "incomplete":
                                record["status"] = "evidence-rejected"
                            failure = str(exc)
                            if phase in PHASES:
                                record["arms"][role]["phases"][phase] = "evidence-rejected"
                        checked = _clock(clock, checked)
                        if cancelled():
                            raise Cancelled("cancelled while validating " + phase)
                        phase_limit = (PREPARE_LIMIT if phase == "prepare" else
                                       MUTATION_LIMIT if phase in MUTATIONS else READ_LIMIT)
                        if checked >= min(pair_end, begun + phase_limit):
                            raise DeadlineExceeded("deadline while validating " + phase)
                    last = _clock(clock, checked)
                    if cancelled():
                        raise Cancelled("cancelled while validating " + phase)
                    phase_limit = (PREPARE_LIMIT if phase == "prepare" else
                                   MUTATION_LIMIT if phase in MUTATIONS else READ_LIMIT)
                    if last >= min(pair_end, begun + phase_limit):
                        raise DeadlineExceeded("deadline while validating " + phase)
                    if phase_failed:
                        break
                except (DeadlineExceeded, Cancelled, DriverError) as exc:
                    failure = str(exc)
                    status = ("timeout" if isinstance(exc, DeadlineExceeded) else
                              "cancelled" if isinstance(exc, Cancelled) else
                              "uncertain" if not isinstance(exc, ArmAborted) or
                              any(r["outcome"] == "uncertain" for r in exc.partial.values())
                              else "failed")
                    if phase in PHASES:
                        for role in ROLES:
                            record["arms"][role]["phases"][phase] = status
                    for role, response in getattr(exc, "partial", {}).items():
                        record["arms"][role]["observations"][phase] = response
                        if phase in PHASES:
                            record["arms"][role]["phases"][phase] = (
                                "completed-unverified" if response["outcome"] == "ok"
                                else response["outcome"])
                    record["status"] = status
                    break
        finally:
            try:
                record["arms"]["target"]["cleanup"] = _cleanup_one(
                    driver, attempt["arms"]["target"], states["target"])
            finally:
                record["arms"]["control"]["cleanup"] = _cleanup_one(
                    driver, attempt["arms"]["control"], states["control"])
        previous_end = _clock(clock, last)
        if any(record["arms"][role]["cleanup"]["status"] != "simulated-verified" for role in ROLES):
            record["status"] = result["status"] = "cleanup-unverified"
            record["error"] = failure or "cleanup not proven"
            break
        if failure is not None:
            if record["status"] == "incomplete":
                record["status"] = "stopped"
            record["error"] = failure
            result["status"] = record["status"]
            break
        record["status"] = "simulated-complete"
    else:
        result["status"] = "simulated-complete"
    return result
