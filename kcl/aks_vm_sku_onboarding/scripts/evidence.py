"""Pure validation of captured Kubernetes evidence; makes no cloud assertions."""

import re
from uuid import UUID


def require(condition, message):
    if not condition:
        raise ValueError(message)


def ready(resource):
    metadata = resource.get("metadata", {})
    conditions = resource.get("status", {}).get("conditions", [])
    return not metadata.get("deletionTimestamp") and any(
        condition.get("type") == "Ready" and condition.get("status") == "True"
        for condition in conditions
    )


def uid(value):
    require(isinstance(value, str), "missing UID")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError("invalid UID") from exc
    require(parsed.int != 0 and str(parsed) == value.lower(), "invalid UID")
    return str(parsed)


def verify_peer(node, pod, service, endpoints):
    """Check that the only service endpoint is a Ready pod on a system node."""
    node_name = node.get("metadata", {}).get("name")
    pod_metadata = pod.get("metadata", {})
    pod_uid = uid(pod_metadata.get("uid"))
    require(isinstance(node_name, str) and node_name, "missing peer node")
    require(ready(node) and ready(pod), "peer not Ready")
    require(node.get("metadata", {}).get("labels", {}).get(
        "kubernetes.azure.com/agentpool") == "system", "peer is not on system pool")
    require(pod.get("spec", {}).get("nodeName") == node_name, "peer placement mismatch")
    cluster_ip = service.get("spec", {}).get("clusterIP")
    require(isinstance(cluster_ip, str) and cluster_ip not in ("", "None"), "missing ClusterIP")
    subsets = endpoints.get("subsets")
    require(isinstance(subsets, list) and len(subsets) == 1, "invalid peer endpoints")
    addresses = subsets[0].get("addresses", [])
    require(len(addresses) == 1 and not subsets[0].get("notReadyAddresses"), "invalid peer endpoint count")
    address = addresses[0]
    require(address.get("targetRef", {}).get("uid") == pod_uid, "peer endpoint UID mismatch")
    require(address.get("ip") == pod.get("status", {}).get("podIP") and address.get("ip"),
            "peer endpoint IP mismatch")
    return node_name


def verify_pod_phase(scope, nodes, pods, logs):
    """Require one Ready, identity-matched probe pod per Ready probe node."""
    count = scope.get("count")
    require(type(count) is int and count in (1, 50), "invalid expected count")
    require(len(nodes) == count and len(pods) == count, "wrong node or pod count")
    require(scope.get("arch") in ("x64", "arm64"), "invalid architecture")
    require(isinstance(scope.get("size"), str) and scope["size"], "missing SKU")
    digest = scope.get("image_digest")
    require(isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest),
            "missing immutable probe image digest")
    run = uid(scope.get("run"))
    peer = scope.get("peer")
    require(isinstance(peer, str) and peer, "missing verified peer")
    vmss = scope.get("vmss")
    require(isinstance(vmss, str) and re.fullmatch(
        r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.Compute/"
        r"virtualMachineScaleSets/[^/]+", vmss, re.I), "invalid VMSS ID")
    names = [node.get("metadata", {}).get("name") for node in nodes]
    require(all(isinstance(name, str) and name for name in names)
            and len(set(names)) == count and peer not in names, "invalid node placement")
    by_name = dict(zip(names, nodes))
    pod_nodes = [pod.get("spec", {}).get("nodeName") for pod in pods]
    require(len(set(pod_nodes)) == count and set(pod_nodes) == set(names), "pod placement mismatch")
    proof = []
    for pod in pods:
        name = pod["spec"]["nodeName"]
        node = by_name[name]
        meta = node.get("metadata", {})
        labels = meta.get("labels", {})
        info = node.get("status", {}).get("nodeInfo", {})
        pod_meta = pod.get("metadata", {})
        pod_labels = pod_meta.get("labels", {})
        require(ready(node) and ready(pod), "node or pod not Ready")
        require(labels.get("kubernetes.azure.com/agentpool") == "probe", "wrong pool")
        require(str(labels.get("node.kubernetes.io/instance-type", "")).casefold()
                == scope["size"].casefold(), "wrong SKU")
        require(info.get("architecture") == {"x64": "amd64", "arm64": "arm64"}[scope["arch"]],
                "wrong architecture")
        require(pod_labels.get("run") == run and pod_labels.get("role") == "probe", "wrong pod identity")
        containers = [c for c in pod.get("spec", {}).get("containers", []) if c.get("name") == "probe"]
        statuses = [c for c in pod.get("status", {}).get("containerStatuses", []) if c.get("name") == "probe"]
        require(len(containers) == len(statuses) == 1
                and str(containers[0].get("image", "")).endswith("@" + digest)
                and str(statuses[0].get("imageID", "")).endswith(digest)
                and statuses[0].get("ready") is True, "probe image identity mismatch")
        pod_uid, node_uid = uid(pod_meta.get("uid")), uid(meta.get("uid"))
        boot = uid(info.get("bootID"))
        provider = node.get("spec", {}).get("providerID")
        require(isinstance(provider, str) and re.fullmatch(
            "azure://" + re.escape(vmss) + r"/virtualMachines/[0-9]+", provider, re.I),
            "provider ID does not match VMSS")
        records = logs.get(pod_uid)
        require(isinstance(records, list) and records and all(
            isinstance(record, dict) and record.get("node") == name for record in records),
            "missing or mismatched probe logs")
        last = records[-1]
        require(last.get("ok") is True and last.get("dns") is True and last.get("https") is True
                and last.get("peer") == peer and type(last.get("cpu")) is int
                and last["cpu"] == 333328333350000 and type(last.get("ram")) is int
                and last["ram"] == 4194304, "incomplete probe proof")
        proof.append({"pod": pod_uid, "node": node_uid, "boot": boot, "provider": provider.lower()})
    for key in ("pod", "node", "boot", "provider"):
        require(len({row[key] for row in proof}) == count, "duplicate " + key)
    if count == 50:
        require(uid(scope.get("single")) in {row["pod"] for row in proof}, "single pod was replaced")
    return proof
