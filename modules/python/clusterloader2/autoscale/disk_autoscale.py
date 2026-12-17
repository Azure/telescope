"""Verify node autoscaling at Azure Disk CSI attachment boundaries."""

import argparse
import csv
import json
import os
import random
import re
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import yaml
import numpy as np
from kubernetes.client import V1DeleteOptions, V1Preconditions
from kubernetes.client.exceptions import ApiException

from clients.kubernetes_client import KubernetesClient
from clusterloader2.autoscale.autoscale import _build_report_template
from clusterloader2.autoscale.controller_monitor import ControllerMonitor
from utils.logger_config import get_logger

logger = get_logger(__name__)
DRIVER = "disk.csi.azure.com"
WORKLOAD = "disk-workload"
LABEL = f"app={WORKLOAD}"
MAX_WORKLOAD_NODES = 5000
MAX_UNASSIGNED_PENDING_PODS = 1000
RECOVERY_CHECK_SECONDS = 60
RECOVERY_GRACE_SECONDS = 120
RECOVERY_MAX_ATTEMPTS = 3
POD_TIMING_COLUMNS = (
    "pod_name", "pod_uid", "node_name", "requested_at", "pod_created_at",
    "pod_started_at", "ready_transition_at", "ready_observed_at",
    "e2e_ready_seconds", "phase",
)
NODE_TIMING_COLUMNS = (
    "node_name", "node_uid", "requested_at", "node_registered_at",
    "ready_transition_at", "ready_observed_at", "e2e_ready_seconds",
)


def stage_targets(node_count, disks_per_node, pod_count=None):
    """Add 400-1000 pods per batch, capped at the target node disk capacity."""
    if not 2 <= node_count <= MAX_WORKLOAD_NODES or disks_per_node < 1:
        raise ValueError(
            f"The boundary test requires 2-{MAX_WORKLOAD_NODES} nodes "
            "and a positive disk limit"
        )
    replicas, previous_nodes = 1, 1
    capacity = node_count * disks_per_node
    if pod_count is not None:
        if not capacity - disks_per_node < pod_count <= capacity:
            raise ValueError(f"{pod_count} pods do not require exactly {node_count} nodes "
                             f"at the observed limit of {disks_per_node} disks per node")
        capacity = pod_count
    while replicas < capacity:
        replicas = min(capacity, replicas + random.randint(400, 1000))
        expected_nodes = (replicas + disks_per_node - 1) // disks_per_node
        yield expected_nodes, replicas, expected_nodes > previous_nodes
        previous_nodes = expected_nodes


def disk_limit(kube, node_name):
    drivers = kube.storage.read_csi_node(node_name).spec.drivers
    for driver in drivers:
        if driver.name == DRIVER and driver.allocatable:
            count = driver.allocatable.count
            if count is not None and count > 0:
                return count
    raise ValueError(f"{node_name} does not advertise a positive {DRIVER} disk limit")


def is_ready(resource):
    return any(
        condition.type == "Ready" and condition.status == "True"
        for condition in resource.status.conditions or []
    )


def overpacked_pending_pods(nodes, pods, limit):
    by_node = {}
    for pod in pods:
        by_node.setdefault(pod.spec.node_name, []).append(pod)
    candidates = {}
    for node in nodes:
        assigned = by_node.get(node.metadata.name, [])
        running = [
            pod for pod in assigned
            if pod.status.phase == "Running"
            and not getattr(pod.metadata, "deletion_timestamp", None)
        ]
        if (not is_ready(node) or node.spec.unschedulable
                or len(assigned) <= limit or len(running) != limit):
            continue
        for pod in assigned:
            if (pod.status.phase == "Pending"
                    and not getattr(pod.metadata, "deletion_timestamp", None)):
                candidates[pod.metadata.name] = (pod, node)
    return candidates


def recovery_identity(pod, node):
    return pod.metadata.uid, node.metadata.name, node.metadata.uid


def recover_overpacked_pods(kube, namespace, selector, nodes, pods, limit, recovery, report):
    now = time.monotonic()
    candidates = overpacked_pending_pods(nodes, pods, limit)
    pending = recovery["pending"]
    for name in list(pending):
        if (name not in candidates
                or pending[name]["identity"] != recovery_identity(*candidates[name])):
            del pending[name]
    if now < recovery["next_check"]:
        return
    recovery["next_check"] = now + RECOVERY_CHECK_SECONDS
    limits = {}
    mature = {}
    for name, (pod, node) in candidates.items():
        node_name = node.metadata.name
        if node_name not in limits:
            limits[node_name] = disk_limit(kube, node_name)
        if limits[node_name] != limit:
            logger.warning(
                "Skipping overpacking recovery on %s: CSI limit=%s, expected=%s",
                node_name, limits[node_name], limit,
            )
            pending.pop(name, None)
            continue
        observation = pending.setdefault(name, {
            "identity": recovery_identity(pod, node), "since": now,
        })
        if now - observation["since"] >= RECOVERY_GRACE_SECONDS:
            mature[name] = observation["identity"]
    if not mature:
        return

    fresh_nodes = kube.get_nodes(label_selector=selector)
    fresh_pods = kube.api.list_namespaced_pod(namespace, label_selector=LABEL).items
    fresh = overpacked_pending_pods(fresh_nodes, fresh_pods, limit)
    limits = {}
    for name, identity in mature.items():
        if name not in fresh or recovery_identity(*fresh[name]) != identity:
            pending.pop(name, None)
            continue
        _, node = fresh[name]
        node_name = node.metadata.name
        if node_name not in limits:
            limits[node_name] = disk_limit(kube, node_name)
        if limits[node_name] != limit:
            logger.warning("CSI limit changed on %s; skipping overpacking recovery", node_name)
            pending.pop(name, None)
            continue
        entry = None
        try:
            pod = kube.api.read_namespaced_pod(name, namespace)
            if (pod.metadata.uid != identity[0] or pod.spec.node_name != node_name
                    or pod.status.phase != "Pending" or pod.metadata.deletion_timestamp):
                pending.pop(name, None)
                continue
            if not pod.metadata.uid or not pod.metadata.resource_version:
                raise ValueError(f"Cannot safely recover {name}: missing pod UID or resourceVersion")
            attempts = recovery["attempts"].get(name, 0)
            if attempts >= RECOVERY_MAX_ATTEMPTS:
                raise ValueError(
                    f"Overpacking recovery exhausted for {name} on {node_name}: "
                    f"{attempts} deletions, disk_limit={limit}"
                )
            entry = {
                "pod_name": name, "pod_uid": pod.metadata.uid, "node_name": node_name,
                "disk_limit": limit, "attempt": attempts + 1,
                "requested_at": datetime.now(timezone.utc).isoformat(), "result": "failure",
            }
            report["overpacking_recovery"]["deletions"].append(entry)
            kube.api.delete_namespaced_pod(name, namespace, body=V1DeleteOptions(
                preconditions=V1Preconditions(
                    uid=pod.metadata.uid, resource_version=pod.metadata.resource_version,
                ),
            ))
        except ApiException as error:
            if error.status not in (404, 409):
                if entry is not None:
                    entry["status"] = error.status
                raise
            if entry is not None:
                entry.update(result="skipped", status=error.status)
            logger.warning(
                "Overpacking recovery skipped %s after concurrent pod change (HTTP %s)",
                name, error.status,
            )
        else:
            recovery["attempts"][name] = attempts + 1
            entry["result"] = "deleted"
            logger.info(
                "Deleted excess Pending pod %s on %s (CSI limit=%s, recovery attempt=%s)",
                name, node_name, limit, attempts + 1,
            )
        pending.pop(name, None)


def summarize_pod_readiness(samples, expected_pod_count):
    """Only publish latency percentiles when all requested pods were observed Ready."""
    complete = expected_pod_count is not None and len(samples) == expected_pod_count
    percentiles = (
        np.percentile(
            [sample["e2e_ready_seconds"] for sample in samples.values()],
            [50, 90, 99],
            method="linear",
        ).tolist()
        if complete and samples else [None, None, None]
    )
    return {
        "sample_count": len(samples),
        "expected_pod_count": expected_pod_count,
        "complete": complete,
        "p50": percentiles[0],
        "p90": percentiles[1],
        "p99": percentiles[2],
    }


def create_stage_timings(requested_at, previous_replicas, replicas):
    return {
        "requested_at": requested_at,
        "pods": {
            f"{WORKLOAD}-{index}": {
                **dict.fromkeys(POD_TIMING_COLUMNS),
                "pod_name": f"{WORKLOAD}-{index}",
                "requested_at": requested_at,
                "phase": "NotObserved",
            }
            for index in range(previous_replicas, replicas)
        },
        "nodes": {},
    }


def resource_timestamp(resource, attribute):
    value = getattr(resource, attribute, None)
    return value.isoformat() if value is not None else None


def ready_transition_timestamp(resource):
    for condition in resource.status.conditions or []:
        if condition.type == "Ready" and condition.status == "True":
            return resource_timestamp(condition, "last_transition_time")
    return None


def record_timing_rows(timings, nodes, pods, old_nodes, elapsed, readiness_samples):
    observed_at = datetime.now(timezone.utc).isoformat()
    for node in nodes:
        name = node.metadata.name
        if name in old_nodes:
            continue
        row = timings["nodes"].setdefault(name, {
            **dict.fromkeys(NODE_TIMING_COLUMNS),
            "node_name": name,
            "node_uid": getattr(node.metadata, "uid", None),
            "requested_at": timings["requested_at"],
            "node_registered_at": resource_timestamp(node.metadata, "creation_timestamp"),
        })
        if row["ready_observed_at"] is None and is_ready(node) and not node.spec.unschedulable:
            row.update(
                ready_transition_at=ready_transition_timestamp(node),
                ready_observed_at=observed_at,
                e2e_ready_seconds=elapsed,
            )
    for pod in pods:
        name = pod.metadata.name
        if name not in timings["pods"]:
            continue
        row = timings["pods"][name]
        if row["pod_uid"] is not None and row["pod_uid"] != pod.metadata.uid:
            row.update(dict.fromkeys(POD_TIMING_COLUMNS))
            row.update(pod_name=name, requested_at=timings["requested_at"])
        row.update(
            pod_uid=pod.metadata.uid,
            node_name=pod.spec.node_name,
            pod_created_at=resource_timestamp(pod.metadata, "creation_timestamp"),
            pod_started_at=resource_timestamp(pod.status, "start_time"),
            phase=pod.status.phase,
        )
        sample = readiness_samples.get(name)
        if sample and row["ready_observed_at"] is None:
            row.update(
                ready_transition_at=ready_transition_timestamp(pod),
                ready_observed_at=observed_at,
                e2e_ready_seconds=sample["e2e_ready_seconds"],
            )


def write_timing_tables(report, report_file):
    for kind in ("pod", "node"):
        rows = [
            row for stage in report["stages"]
            for row in stage.get("timings", {}).get(f"{kind}s", {}).values()
        ]
        report[f"{kind}_timings"] = rows
    for kind, columns in (("pod", POD_TIMING_COLUMNS), ("node", NODE_TIMING_COLUMNS)):
        path = Path(report_file).with_name(f"{kind}-readiness.csv")
        with path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=columns)
            writer.writeheader()
            writer.writerows(report[f"{kind}_timings"])


def scale_up_evidence(events, pod_uid, existing_node_count):
    events = [event for event in events if event.involved_object.uid == pod_uid]
    volume_events = [
        event for event in events
        if event.reason == "FailedScheduling"
        and (existing_node_count == 0 or re.search(
            r"\b[1-9]\d* node\(s\) exceed max volume count\b", event.message or ""
        ))
    ]
    scale_events = [event for event in events if event.reason == "TriggeredScaleUp"]
    if not volume_events or not scale_events:
        return None
    return {
        "failed_scheduling": volume_events[-1].message,
        "triggered_scale_up": scale_events[-1].message,
    }


def verify_disks(kube, namespace, pods, node_names, limit, full):
    """Require distinct bound Azure disks, attached to each pod's actual node."""
    distribution = Counter(pod.spec.node_name for pod in pods)
    if set(distribution) != node_names:
        raise ValueError(f"Unexpected pod placement: {dict(distribution)}")
    if any(count > limit or (full and count != limit) for count in distribution.values()):
        raise ValueError(f"Unexpected disk density: {dict(distribution)}, limit={limit}")
    claims = {
        claim.metadata.name: claim
        for claim in kube.api.list_namespaced_persistent_volume_claim(namespace).items
    }
    attachments = {
        (attachment.spec.source.persistent_volume_name, attachment.spec.node_name)
        for attachment in kube.storage.list_volume_attachment().items
        if attachment.spec.attacher == DRIVER
        and attachment.status and attachment.status.attached
    }
    handles = set()
    volumes_by_name = {
        volume.metadata.name: volume
        for volume in kube.api.list_persistent_volume().items
    }
    for pod in pods:
        volumes = [
            volume.persistent_volume_claim
            for volume in pod.spec.volumes or [] if volume.persistent_volume_claim
        ]
        if len(volumes) != 1:
            raise ValueError(f"{pod.metadata.name} must use exactly one PVC")
        claim = claims[volumes[0].claim_name]
        if claim.status.phase != "Bound":
            raise ValueError(f"PVC {claim.metadata.name} is not Bound")
        volume = volumes_by_name[claim.spec.volume_name]
        if not volume.spec.csi or volume.spec.csi.driver != DRIVER:
            raise ValueError(f"PV {volume.metadata.name} is not an Azure Disk CSI volume")
        if volume.spec.csi.volume_handle in handles:
            raise ValueError("Two workload pods share the same Azure disk")
        handles.add(volume.spec.csi.volume_handle)
        if (volume.metadata.name, pod.spec.node_name) not in attachments:
            raise ValueError(f"PV {volume.metadata.name} is not attached to its pod's node")
    if len(claims) != len(pods):
        raise ValueError(f"Expected {len(pods)} PVCs, found {len(claims)}")
    return dict(distribution)


def log_workload_progress(nodes, expected_nodes, pods, replicas, elapsed, previous=None):
    ready_nodes = sum(is_ready(node) and not node.spec.unschedulable for node in nodes)
    ready_pods = sum(pod.status.phase == "Running" and is_ready(pod) for pod in pods)
    counts = (ready_nodes, len(nodes), expected_nodes, ready_pods, len(pods), replicas)
    if previous is None or counts != previous[0] or elapsed - previous[1] >= 60:
        logger.info(
            "Workload nodes: ready=%s, observed=%s, target=%s; "
            "pods: ready=%s, observed=%s, target=%s; elapsed=%.0fs",
            *counts, elapsed,
        )
        return counts, elapsed
    return previous


def wait_for_stage(kube, namespace, selector, replicas, expected_nodes, limit,
                   old_nodes, overflow, timeout, interval=5, started=None,
                   previous_replicas=0, readiness_samples=None, timings=None):
    started = time.monotonic() if started is None else started
    deadline = started + timeout
    evidence = None
    node_ready_seconds = None
    running_seconds = None
    progress = None
    readiness_samples = {} if readiness_samples is None else readiness_samples
    new_pod_names = {
        f"{WORKLOAD}-{index}" for index in range(previous_replicas, replicas)
    }
    if timings is None:
        timings = create_stage_timings(
            datetime.now(timezone.utc).isoformat(), previous_replicas, replicas
        )
    while True:
        nodes = kube.get_nodes(label_selector=selector)
        pods = kube.api.list_namespaced_pod(namespace, label_selector=LABEL).items
        node_names = {node.metadata.name for node in nodes}
        if len(nodes) > expected_nodes:
            raise ValueError(f"Expected {expected_nodes} workload nodes, found {len(nodes)}")
        if overflow and evidence is None:
            for pod in pods:
                if pod.metadata.name not in new_pod_names:
                    continue
                events = kube.api.list_namespaced_event(
                    namespace, field_selector=f"involvedObject.name={pod.metadata.name}"
                ).items
                evidence = scale_up_evidence(
                    events, pod.metadata.uid, len(old_nodes)
                )
                if evidence:
                    evidence["pod_name"] = pod.metadata.name
                    break
        elapsed = time.monotonic() - started
        progress = log_workload_progress(nodes, expected_nodes, pods, replicas, elapsed, progress)
        for pod in pods:
            name = pod.metadata.name
            if name not in new_pod_names:
                continue
            sample = readiness_samples.get(name)
            if sample and sample["pod_uid"] != pod.metadata.uid:
                del readiness_samples[name]
            if pod.status.phase == "Running" and is_ready(pod):
                readiness_samples.setdefault(name, {
                    "pod_uid": pod.metadata.uid,
                    "e2e_ready_seconds": elapsed,
                })
        record_timing_rows(timings, nodes, pods, old_nodes, elapsed, readiness_samples)
        nodes_ready = len(nodes) == expected_nodes and all(
            is_ready(node) and not node.spec.unschedulable for node in nodes
        )
        all_running = len(pods) == replicas and all(
            pod.status.phase == "Running" for pod in pods
        )
        if nodes_ready and node_ready_seconds is None:
            node_ready_seconds = elapsed
        if all_running and running_seconds is None:
            running_seconds = elapsed
        if nodes_ready and all_running and all(is_ready(pod) for pod in pods):
            if overflow and evidence is None:
                # Events may arrive after the pod becomes Ready.
                pass
            else:
                if not old_nodes.issubset(node_names):
                    raise ValueError("An existing workload node disappeared during scale-up")
                if limit is None:
                    limit = disk_limit(kube, nodes[0].metadata.name)
                for node in nodes:
                    if disk_limit(kube, node.metadata.name) != limit:
                        raise ValueError("Workload nodes advertise different disk limits")
                new_pod_nodes = {
                    pod.spec.node_name for pod in pods if pod.metadata.name in new_pod_names
                }
                if overflow and not (node_names - old_nodes).issubset(new_pod_nodes):
                    raise ValueError("New batch pods did not run on every newly added node")
                distribution = verify_disks(
                    kube, namespace, pods, node_names, limit,
                    full=replicas == expected_nodes * limit,
                )
                return {
                    "replicas": replicas,
                    "node_count": expected_nodes,
                    "phase": "bootstrap" if not old_nodes else (
                        "overflow" if overflow else "fill"
                    ),
                    "disks_per_node": limit,
                    "node_ready_seconds": node_ready_seconds,
                    "all_pods_running_seconds": running_seconds,
                    "all_pods_storage_ready_seconds": elapsed,
                    "pods_per_node": distribution,
                    "evidence": evidence,
                    "pod_readiness_samples": readiness_samples,
                    "timings": timings,
                    "pod_readiness_e2e_seconds": summarize_pod_readiness(
                        readiness_samples, replicas - previous_replicas
                    ),
                }, node_names
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Stage timed out: replicas={replicas}, expected_nodes={expected_nodes}, "
                f"observed_nodes={len(nodes)}, observed_pods={len(pods)}, "
                f"disk_limit_scale_up_evidence={evidence}"
            )
        time.sleep(interval)


def run_ramp(kube, namespace, selector, node_count, limit, old_nodes,
             timeout, batch_interval, report, monitor=None):
    targets = iter(stage_targets(node_count, limit, report["pod_count"]))
    target = next(targets, None)
    previous_replicas = 1
    next_request = time.monotonic()
    deadline = None
    stages = []
    evidence = None
    progress = None
    backlog_logged_at = None
    recovery = {"next_check": 0, "pending": {}, "attempts": {}}
    report["max_unassigned_pending_pods"] = MAX_UNASSIGNED_PENDING_PODS
    report["overpacking_recovery"] = {
        "check_interval_seconds": RECOVERY_CHECK_SECONDS,
        "grace_period_seconds": RECOVERY_GRACE_SECONDS,
        "max_attempts_per_pod": RECOVERY_MAX_ATTEMPTS,
        "attempts_by_pod": recovery["attempts"],
        "deletions": [],
    }
    while True:
        if monitor:
            monitor.check()
        now = time.monotonic()
        pods = None
        backlog = 0
        if target is not None and now >= next_request and stages:
            pods = kube.api.list_namespaced_pod(namespace, label_selector=LABEL).items
            backlog = sum(
                pod.status.phase == "Pending" and not pod.spec.node_name for pod in pods
            )
        if backlog > MAX_UNASSIGNED_PENDING_PODS:
            if backlog_logged_at is None or now - backlog_logged_at >= 60:
                logger.info(
                    "Deferring next batch: unassigned Pending pods=%s, threshold=%s",
                    backlog, MAX_UNASSIGNED_PENDING_PODS,
                )
                backlog_logged_at = now
        elif target is not None and now >= next_request:
            now = time.monotonic()
            expected_nodes, replicas, _ = target
            requested_at = datetime.now(timezone.utc).isoformat()
            stage = {
                "requested_at": requested_at,
                "replicas": replicas,
                "node_count": expected_nodes,
                "new_pod_count": replicas - previous_replicas,
                "phase": "ramp",
                "result": "failure",
                "pod_readiness_samples": {},
                "timings": create_stage_timings(requested_at, previous_replicas, replicas),
            }
            report["stages"].append(stage)
            stages.append((stage, now))
            logger.info("Requesting %s pods during timed ramp", replicas)
            kube.app.patch_namespaced_stateful_set_scale(
                WORKLOAD, namespace, {"spec": {"replicas": replicas}}
            )
            previous_replicas = replicas
            next_request = now + batch_interval
            deadline = now + timeout
            target = next(targets, None)
            backlog_logged_at = None
            pods = None

        nodes = kube.get_nodes(label_selector=selector)
        if pods is None:
            pods = kube.api.list_namespaced_pod(namespace, label_selector=LABEL).items
        if len(nodes) > node_count:
            raise ValueError(f"Expected at most {node_count} workload nodes, found {len(nodes)}")
        recover_overpacked_pods(
            kube, namespace, selector, nodes, pods, limit, recovery, report,
        )
        observed = time.monotonic()
        progress = log_workload_progress(
            nodes, expected_nodes, pods, previous_replicas, observed - stages[0][1], progress
        )
        if evidence is None:
            events_by_uid = {}
            for event in kube.api.list_namespaced_event(namespace).items:
                events_by_uid.setdefault(event.involved_object.uid, []).append(event)
            for pod in pods:
                if pod.metadata.name == f"{WORKLOAD}-0":
                    continue
                evidence = scale_up_evidence(
                    events_by_uid.get(pod.metadata.uid, []), pod.metadata.uid, len(old_nodes)
                )
                if evidence:
                    evidence["pod_name"] = pod.metadata.name
                    report["ramp_scale_up_evidence"] = evidence
                    break
        for stage, started in stages:
            samples = stage["pod_readiness_samples"]
            names = stage["timings"]["pods"]
            batch_pods = [pod for pod in pods if pod.metadata.name in names]
            for pod in batch_pods:
                name = pod.metadata.name
                if name in samples and samples[name]["pod_uid"] != pod.metadata.uid:
                    del samples[name]
                if pod.status.phase == "Running" and is_ready(pod):
                    samples.setdefault(name, {
                        "pod_uid": pod.metadata.uid,
                        "e2e_ready_seconds": observed - started,
                    })
            record_timing_rows(
                stage["timings"], [], batch_pods, old_nodes, observed - started, samples
            )
            stage["pod_readiness_e2e_seconds"] = summarize_pod_readiness(
                samples, stage["new_pod_count"]
            )
        # Node timing has one common origin; nodes cannot be attributed to overlapping batches.
        if stages:
            first, started = stages[0]
            record_timing_rows(
                first["timings"], nodes, [], old_nodes, observed - started, {}
            )
        all_ready = (
            target is None and len(nodes) == node_count
            and all(is_ready(node) and not node.spec.unschedulable for node in nodes)
            and len(pods) == report["pod_count"]
            and all(pod.status.phase == "Running" and is_ready(pod) for pod in pods)
        )
        if all_ready and evidence is not None:
            node_names = {node.metadata.name for node in nodes}
            if not old_nodes.issubset(node_names):
                raise ValueError("An existing workload node disappeared during scale-up")
            if any(disk_limit(kube, name) != limit for name in node_names):
                raise ValueError("Workload nodes advertise different disk limits")
            report["final_pods_per_node"] = verify_disks(
                kube, namespace, pods, node_names, limit, full=len(pods) == node_count * limit
            )
            report["ramp_all_pods_storage_ready_seconds"] = observed - stages[0][1]
            for stage, _ in stages:
                stage["result"] = "success"
            return
        if backlog > MAX_UNASSIGNED_PENDING_PODS and observed >= next_request + timeout:
            raise TimeoutError(
                f"Batch backlog wait timed out: unassigned_pending_pods={backlog}, "
                f"threshold={MAX_UNASSIGNED_PENDING_PODS}, submitted_pods={previous_replicas}, "
                f"observed_nodes={len(nodes)}"
            )
        if target is None and observed >= deadline:
            raise TimeoutError(
                f"Ramp timed out: expected_nodes={node_count}, observed_nodes={len(nodes)}, "
                f"observed_pods={len(pods)}, disk_limit_scale_up_evidence={evidence}"
            )
        delay = (
            5 if target is None or backlog > MAX_UNASSIGNED_PENDING_PODS
            else min(5, max(0, next_request - time.monotonic()))
        )
        time.sleep(delay)


def cleanup(kube, namespace, selector, timeout, storage_timeout, result_file):
    volume_names = {
        volume.metadata.name for volume in kube.api.list_persistent_volume().items
        if volume.spec.claim_ref and volume.spec.claim_ref.namespace == namespace
    }
    storage_deadline = time.monotonic() + storage_timeout * 60
    kube.api.delete_namespace(namespace)
    while True:
        claims = [
            claim for claim in kube.api.list_persistent_volume_claim_for_all_namespaces().items
            if claim.metadata.namespace == namespace
        ]
        volumes = [
            volume for volume in kube.api.list_persistent_volume().items
            if volume.spec.claim_ref and volume.spec.claim_ref.namespace == namespace
        ]
        volume_names.update(volume.metadata.name for volume in volumes)
        attachments = [
            attachment for attachment in kube.storage.list_volume_attachment().items
            if attachment.spec.source.persistent_volume_name in volume_names
        ]
        storage = {
            "pvc_remaining": len(claims),
            "pv_remaining": len(volumes),
            "volume_attachments_remaining": len(attachments),
        }
        if not claims and not volumes and not attachments:
            break
        if time.monotonic() >= storage_deadline:
            raise TimeoutError(f"Storage cleanup timed out: {storage}")
        time.sleep(10)
    Path(result_file).parent.mkdir(parents=True, exist_ok=True)
    with open(result_file, "w", encoding="utf-8") as file:
        json.dump(storage, file)
    deadline = time.monotonic() + timeout
    while True:
        nodes = kube.get_nodes(label_selector=selector)
        if not nodes:
            return storage
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Workload pool did not return to zero nodes: {len(nodes)} remain")
        time.sleep(10)


def execute(kube, node_count, selector, storage_class, timeout, down_timeout,
            storage_timeout, report_file, batch_interval=0, pod_count=None, monitor_controller=False):
    report = {"result": "failure", "stages": [], "node_count": node_count}
    namespace = f"autoscale-disk-{uuid.uuid4().hex[:12]}"
    created = False
    monitor = None
    try:
        if node_count is None or not 2 <= node_count <= MAX_WORKLOAD_NODES:
            raise ValueError(
                f"The boundary test requires 2-{MAX_WORKLOAD_NODES} workload nodes"
            )
        if min(timeout, down_timeout, storage_timeout) <= 0:
            raise ValueError("All timeouts must be positive")
        if batch_interval < 0:
            raise ValueError("Batch interval must be nonnegative")
        if kube.get_nodes(label_selector=selector):
            raise ValueError("Start with zero workload nodes to verify scale-from-zero")
        report["namespace"] = namespace
        storage = kube.storage.read_storage_class(storage_class)
        if (storage.provisioner != DRIVER or storage.reclaim_policy != "Delete"
                or storage.volume_binding_mode != "WaitForFirstConsumer"):
            raise ValueError("StorageClass must use Azure Disk CSI, Delete and WaitForFirstConsumer")
        manifest_path = Path(__file__).with_name("config") / "disk_statefulset.yaml"
        with manifest_path.open(encoding="utf-8") as file:
            manifest = yaml.safe_load(file)
        manifest["spec"]["template"]["spec"]["nodeSelector"] = {
            key.strip(): value.strip()
            for key, value in (part.split("=", 1) for part in selector.split(","))
        }
        manifest["spec"]["volumeClaimTemplates"][0]["spec"]["storageClassName"] = storage_class
        if monitor_controller:
            if not batch_interval:
                raise ValueError("Controller monitoring requires a timed ramp")
            controller = ControllerMonitor(kube, Path(report_file).parent, report)
            controller.start()
            monitor = controller
        kube.api.create_namespace({"metadata": {"name": namespace}})
        created = True
        kube.app.create_namespaced_stateful_set(namespace, manifest)
        def run_stage(expected_nodes, replicas, overflow, limit, old_nodes, previous_replicas):
            logger.info("Requesting %s pods; expecting %s workload nodes", replicas, expected_nodes)
            requested_at = datetime.now(timezone.utc).isoformat()
            started = time.monotonic()
            stage = {
                "requested_at": requested_at,
                "replicas": replicas,
                "node_count": expected_nodes,
                "new_pod_count": replicas - previous_replicas,
                "pod_readiness_samples": {},
                "timings": create_stage_timings(requested_at, previous_replicas, replicas),
                "result": "failure",
            }
            report["stages"].append(stage)
            try:
                kube.app.patch_namespaced_stateful_set_scale(
                    WORKLOAD, namespace, {"spec": {"replicas": replicas}}
                )
                measurements, old_nodes = wait_for_stage(
                    kube, namespace, selector, replicas, expected_nodes, limit,
                    old_nodes, overflow, timeout, started=started,
                    previous_replicas=previous_replicas,
                    readiness_samples=stage["pod_readiness_samples"],
                    timings=stage["timings"],
                )
                stage.update(measurements)
                stage["result"] = "success"
            finally:
                stage["pod_readiness_e2e_seconds"] = summarize_pod_readiness(
                    stage["pod_readiness_samples"], stage["new_pod_count"]
                )
            return stage, old_nodes

        bootstrap, old_nodes = run_stage(1, 1, True, None, set(), 0)
        limit = bootstrap["disks_per_node"]
        report.update(
            node_count=node_count, disks_per_node=limit,
            pod_count=node_count * limit if pod_count is None else pod_count,
        )
        if monitor:
            monitor.require_span()
        if batch_interval:
            report["batch_interval_seconds"] = batch_interval
            run_ramp(
                kube, namespace, selector, node_count, limit, old_nodes,
                timeout, batch_interval, report, monitor,
            )
        else:
            previous_replicas = 1
            for expected_nodes, replicas, overflow in stage_targets(node_count, limit, pod_count):
                _, old_nodes = run_stage(
                    expected_nodes, replicas, overflow, limit, old_nodes, previous_replicas
                )
                previous_replicas = replicas
        report["result"] = "success"
    except Exception as error:
        report["error"] = str(error)
        logger.exception("Disk-bound autoscale test failed")
        raise
    finally:
        if report["stages"]:
            samples = {
                name: sample for stage in report["stages"]
                for name, sample in stage["pod_readiness_samples"].items()
            }
            report["pod_readiness_e2e_seconds"] = summarize_pod_readiness(
                samples, report.get("pod_count")
            )
        try:
            if created:
                report["storage_cleanup"] = cleanup(
                    kube, namespace, selector, down_timeout, storage_timeout,
                    str(Path(report_file).with_name("storage-cleanup.json")),
                )
        except Exception as error:
            report["result"] = "failure"
            report["cleanup_error"] = str(error)
            logger.exception("Disk-bound autoscale cleanup failed")
            raise
        finally:
            Path(report_file).parent.mkdir(parents=True, exist_ok=True)
            try:
                try:
                    if monitor:
                        monitor.finish()
                finally:
                    write_timing_tables(report, report_file)
            except OSError as error:
                report["result"] = "failure"
                report["timing_export_error"] = str(error)
                logger.exception("Failed to export readiness timing tables")
                raise
            finally:
                with open(report_file, "w", encoding="utf-8") as file:
                    json.dump(report, file, indent=2)
    return report


def collect(report_file, result_file):
    with open(report_file, encoding="utf-8") as file:
        report = json.load(file)
    result = _build_report_template(
        "on-demand", report.get("pod_count", 0), os.environ["CLOUD_INFO"],
        os.environ["RUN_ID"], os.environ["RUN_URL"],
        autoscale_type="disk_boundary", node_count=report["node_count"], data=report,
    )
    Path(result_file).parent.mkdir(parents=True, exist_ok=True)
    with open(result_file, "w", encoding="utf-8") as file:
        file.write(json.dumps(result) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("execute")
    run.add_argument("--node-count", type=int, default=10)
    run.add_argument("--pod-count", type=int)
    run.add_argument("--monitor-controller", action="store_true")
    run.add_argument("--selector", default="cas=dedicated")
    run.add_argument("--storage-class", default="managed-csi")
    run.add_argument("--timeout-seconds", type=int, default=1800)
    run.add_argument("--batch-interval-seconds", type=int, default=0,
                     help="Minimum interval between backlog-gated batches; zero waits for each batch")
    run.add_argument("--scale-down-timeout-seconds", type=int, default=1800)
    run.add_argument("--storage-cleanup-timeout-minutes", type=int, default=30)
    run.add_argument("--report-file", required=True)
    gather = subparsers.add_parser("collect")
    gather.add_argument("--report-file", required=True)
    gather.add_argument("--result-file", required=True)
    args = parser.parse_args()
    if args.command == "execute":
        if args.pod_count is not None and (not args.monitor_controller or args.pod_count < 1):
            parser.error("--pod-count must be positive and requires --monitor-controller")
        execute(
            KubernetesClient(os.path.expanduser("~/.kube/config")),
            args.node_count, args.selector, args.storage_class, args.timeout_seconds,
            args.scale_down_timeout_seconds, args.storage_cleanup_timeout_minutes,
            args.report_file, batch_interval=args.batch_interval_seconds,
            pod_count=args.pod_count, monitor_controller=args.monitor_controller,
        )
    else:
        collect(args.report_file, args.result_file)


if __name__ == "__main__":
    main()
