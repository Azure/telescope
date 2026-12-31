"""Live, single-arm AKS measurements. The caller owns credentials and deadlines."""

import json
import re
import time
from datetime import datetime, timezone

import evidence
from evidence import ready, require, uid


POOL = "kubernetes.azure.com/agentpool"
PHASES = ("prepare", "scale_1", "pod_1", "scale_50", "pod_50", "scale_0")

# The probe opens its readiness port only after a complete successful pass.
SERVER = """
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Identity(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(os.environ["NODE"].encode())

ThreadingHTTPServer(("0.0.0.0", 8080), Identity).serve_forever()
"""

CHECKS = """
import os, json, time, socket, http.client
from datetime import datetime, timezone

while True:
    result = dict(node=os.environ["NODE"], ok=False, dns=False, https=False)
    try:
        stage = "dns"
        address = socket.gethostbyname("peer")
        result["dns"] = True
        stage = "peer"
        peer = http.client.HTTPConnection(address, 8080, timeout=5)
        peer.request("GET", "/")
        response = peer.getresponse()
        result["peer"] = response.read(256).decode()
        if response.status != 200 or not result["peer"] or result["peer"] == result["node"]:
            raise ValueError("invalid peer")
        peer.close()
        stage = "https"
        tls = http.client.HTTPSConnection("www.microsoft.com", timeout=10)
        tls.request("GET", "/robots.txt")
        response = tls.getresponse()
        if response.status != 200 or not response.read(1):
            raise ValueError("robots response %s" % response.status)
        tls.close()
        result["https"] = True
        stage = "compute"
        result["cpu"] = sum(i*i for i in range(100000))
        block = bytearray(b"\\xa5") * 4194304
        result["ram"] = block.count(165)
        if result["cpu"] != 333328333350000 or result["ram"] != 4194304:
            raise ValueError("compute mismatch")
        result["ok"] = True
    except Exception as exc:
        result.update(stage=stage, error=repr(exc))
    result["utc"] = datetime.now(timezone.utc).isoformat()
    print(json.dumps(result), flush=True)
    if result["ok"]:
        break
    time.sleep(3)
"""


def _manifest(a):
    def resource(kind, name, **spec):
        version = "apps/v1" if kind in ("Deployment", "DaemonSet") else "v1"
        meta = dict(name=name, labels={"run": a.run})
        if kind != "Namespace":
            meta["namespace"] = a.probe_ns
        return dict(apiVersion=version, kind=kind, metadata=meta, **spec)

    def controller(role, pool, code, **settings):
        labels = dict(run=a.run, role=role)
        container = dict(name=role, image=a.image, command=["python", "-Bu", "-c", code],
                         env=[dict(name="NODE", valueFrom=dict(fieldRef=dict(fieldPath="spec.nodeName")))],
                         readinessProbe=dict(tcpSocket=dict(port=8080), periodSeconds=2),
                         securityContext=dict(runAsNonRoot=True, runAsUser=65532,
                                              allowPrivilegeEscalation=False,
                                              capabilities=dict(drop=["ALL"]),
                                              seccompProfile=dict(type="RuntimeDefault")))
        pod = dict(nodeSelector={POOL: pool}, containers=[container], automountServiceAccountToken=False)
        if role == "probe":
            pod["tolerations"] = [dict(key="sku-probe", operator="Equal", value=a.run, effect="NoSchedule")]
        else:
            pod["tolerations"] = [dict(key="CriticalAddonsOnly", operator="Exists")]
        template = dict(metadata=dict(labels=labels), spec=pod)
        return resource("Deployment" if role == "peer" else "DaemonSet", role,
                        spec=dict(selector=dict(matchLabels=labels), template=template, **settings))

    service = resource("Service", "peer", spec=dict(type="ClusterIP", ports=[dict(port=8080)],
                                                   selector=dict(run=a.run, role="peer")))
    return [resource("Namespace", a.probe_ns), service, controller("peer", "system", SERVER, replicas=1),
            controller("probe", "probe", CHECKS + SERVER)]


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _within(deadline):
    require(time.monotonic() < deadline, "AKS observation deadline exceeded")


def _get(a, *args):
    return json.loads(a.k("get", *args, "-o", "json"))


def _namespace(a):
    raw = a.k("get", "namespace", a.probe_ns, "--ignore-not-found", "-o", "json")
    if not raw.strip():
        return None
    meta = json.loads(raw)["metadata"]
    require(meta["name"] == a.probe_ns and meta["labels"]["run"] == a.run
            and uid(meta["uid"]) == a.probe_ns_uid and not meta.get("deletionTimestamp"),
            "unowned or terminating namespace")
    return meta


def _pods(a, role):
    return _get(a, "pods", "-n", a.probe_ns, "-l", f"run={a.run},role={role}")["items"]


def _peer(a):
    ns = ("-n", a.probe_ns)
    dep = _get(a, "deployment", "peer", *ns)
    status = dep.get("status", {})
    pods = _pods(a, "peer")
    if (status.get("observedGeneration") != dep["metadata"]["generation"]
            or status.get("readyReplicas") != 1 or len(pods) != 1 or not ready(pods[0])):
        return None
    pod = pods[0]
    node = _get(a, "node", pod["spec"]["nodeName"])
    service = _get(a, "service", "peer", *ns)
    endpoints = _get(a, "endpoints", "peer", *ns)
    if not any(s.get("addresses") for s in endpoints.get("subsets", [])) or not ready(node):
        return None
    container, = pod["spec"]["containers"]
    actual, = pod["status"]["containerStatuses"]
    require(dep["spec"]["replicas"] == 1 and dep["metadata"]["generation"] > 0
            and not dep["metadata"].get("deletionTimestamp") and service["spec"]["type"] == "ClusterIP"
            and container["name"] == actual["name"] == "peer" and container["image"] == a.image
            and actual["ready"] is True and actual["imageID"].endswith(a.probe_digest),
            "peer configuration mismatch")
    return evidence.verify_peer(node, pod, service, endpoints)


def _pool(a, operation, *args, write=False):
    target = () if operation == "list" else ("-n", "probe")
    return a.az("aks", "nodepool", operation, "-g", a.rg, "--cluster-name", a.cluster,
                *target, *args, write=write)


def _mutate(a, operation, before, *args):
    """Never infer rejection from a CLI exit code or an ambiguous error string."""
    start = time.monotonic()
    for attempt, delay in enumerate((15, 30, 60, None)):
        _within(start + 2400)
        try:
            return _pool(a, operation, *args, write=True)
        except RuntimeError as error:
            code = getattr(error, "code", None)
            message = getattr(error, "message", "")
            if (not delay or code not in ("OperationNotAllowed", "EtagMismatch")
                    or not re.search(r"\banother\b.*\boperation\b.*\bin progress\b", message, re.I)
                    or re.search(r"quota|authoriz|forbidden|policy|denied|timeout|timed out|\n", message, re.I)):
                raise
            a.record(f"{operation}-conflict-{attempt}", dict(code=code, message=message, utc=_utc()))
            a.sleep(delay)
            require(_idle(a, closing=operation == "delete") == before, "mutation precondition changed")
            if operation == "add":
                require(_namespace(a) is None, "namespace appeared")
                _vmss(a, operation, absent=True)
            elif operation == "delete":
                require(_namespace(a) is None, "namespace reappeared")
            else:
                require(_namespace(a), "namespace disappeared")


def _owned(a, pool):
    require(pool["id"].casefold() == (a.cluster_id + "/agentPools/probe").casefold()
            and pool["name"] == "probe" and pool["tags"]["skuRun"] == a.run
            and pool["mode"] == "User" and pool["vmSize"].casefold() == a.size.casefold()
            and pool["enableAutoScaling"] is False and pool["osDiskType"] == "Managed"
            and pool["osSku"] == "Ubuntu" and type(pool["count"]) is int, "probe pool mismatch")


def _idle(a, closing=False):
    cluster = a.az("aks", "show", "-g", a.rg, "-n", a.cluster)
    require(cluster["id"].casefold() == a.cluster_id.casefold()
            and cluster["tags"]["skuRun"] == a.run and cluster["provisioningState"] == "Succeeded"
            and cluster["nodeResourceGroup"].casefold() == a.managed.casefold(), "cluster not idle or owned")
    pools = _pool(a, "list")
    system = [p for p in pools if p["name"] == "system"]
    require(len(system) == 1 and system[0]["mode"] == "System" and system[0]["count"] > 0
            and system[0]["provisioningState"] == "Succeeded" and len(pools) in (1, 2),
            "unexpected pool inventory")
    if len(pools) == 2:
        probe, = [p for p in pools if p["name"] != "system"]
        _owned(a, probe)
        states = ("Succeeded", "Failed", "Canceled") if closing else ("Succeeded",)
        require(probe["provisioningState"] in states, "pool not idle")
        return probe


def _vmss(a, phase, absent=False):
    rows = a.az("vmss", "list", "-g", a.managed)
    matches = [v for v in rows if (v.get("tags") or {}).get("aks-managed-poolName") == "probe"
               or (a.probe_vmss and v["id"].casefold() == a.probe_vmss.casefold())]
    if absent:
        require(not matches, "probe VMSS still present")
        return
    require(len(matches) == 1, "expected one probe VMSS")
    vm = matches[0]
    storage = vm["virtualMachineProfile"]["storageProfile"]
    disk, image = storage["osDisk"], storage["imageReference"]
    prefix = f"/subscriptions/{a.sub}/resourceGroups/{a.managed}/providers/Microsoft.Compute/virtualMachineScaleSets/"
    require(re.fullmatch(re.escape(prefix) + "[^/]+", vm["id"], re.I)
            and vm["tags"]["aks-managed-poolName"] == "probe" and vm["tags"]["skuRun"] == a.run
            and vm["sku"]["name"].casefold() == a.size.casefold()
            and isinstance(disk.get("managedDisk"), dict) and not disk.get("diffDiskSettings")
            and (image.get("id") or all(image.get(k) for k in ("publisher", "offer", "sku", "version"))),
            "VMSS identity, disk or image mismatch")
    require(not a.probe_vmss or a.probe_vmss.casefold() == vm["id"].casefold(), "VMSS replaced")
    a.probe_vmss = vm["id"]
    a.record(phase + "-vmss", dict(id=vm["id"], image=image, sku=vm["sku"]["name"], utc=_utc()))


def _prepare(a):
    require(uid(a.run) == a.run and a.arch in ("x64", "arm64")
            and re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", a.image), "invalid workload scope")
    a.probe_digest = a.image.split("@")[1]
    a.probe_nodes, a.probe_single = {}, None
    require(_idle(a) is None and _namespace(a) is None, "probe already present")
    _vmss(a, "prepare", absent=True)
    _mutate(a, "add", None, "--mode", "User", "--node-count", "0", "--node-vm-size", a.size,
            "--vm-set-type", "VirtualMachineScaleSets", "--node-osdisk-type", "Managed",
            "--os-sku", "Ubuntu", "--node-taints", f"sku-probe={a.run}:NoSchedule",
            "--tags", "skuRun=" + a.run)
    pool = _pool(a, "show")
    _owned(a, pool)
    require(pool["provisioningState"] == "Succeeded" and pool["count"] == 0, "pool not empty")
    deadline = time.monotonic() + 600
    ns, *objects = _manifest(a)
    a.record("workload", dict(image_digest=a.probe_digest, items=[ns, *objects]))
    require(_namespace(a) is None, "namespace appeared")
    created = json.loads(a.k("create", "-f", "-", "-o", "json", write=True, stdin=json.dumps(ns)))
    meta = created["metadata"]
    require(meta["name"] == a.probe_ns and meta["labels"]["run"] == a.run, "namespace mismatch")
    a.probe_ns_uid = uid(meta["uid"])
    a.record("namespace", dict(name=a.probe_ns, uid=a.probe_ns_uid))
    require(_namespace(a), "missing namespace")
    a.k("create", "-f", "-", write=True, stdin=json.dumps(dict(apiVersion="v1", kind="List", items=objects)))
    while True:
        _within(deadline)
        a.probe_peer = _peer(a)
        if a.probe_peer:
            require(not _nodes(a) and not _pods(a, "probe"), "probe not empty")
            _within(deadline)
            return dict(count=0, image_digest=a.probe_digest)
        a.sleep(4)


def _nodes(a):
    return _get(a, "nodes", "-l", POOL + "=probe")["items"]


def _identities(a, nodes):
    identities = {}
    for node in nodes:
        meta = node["metadata"]
        labels, info = meta["labels"], node["status"]["nodeInfo"]
        name, provider = meta["name"], node["spec"]["providerID"]
        require(name and name not in identities and name != a.probe_peer and ready(node)
                and labels[POOL] == "probe" and labels["node.kubernetes.io/instance-type"].casefold()
                == a.size.casefold() and info["architecture"] == {"x64": "amd64", "arm64": "arm64"}[a.arch]
                and re.fullmatch("azure://" + re.escape(a.probe_vmss) + "/virtualMachines/[0-9]+",
                                 provider, re.I), "node identity mismatch")
        identities[name] = (uid(meta["uid"]), uid(info["bootID"]), provider.lower())
    require(all(len(set(column)) == len(nodes) for column in zip(*identities.values())),
            "duplicate node identity")
    require(a.probe_nodes.items() <= identities.items(), "original node replaced")
    return identities


def _observe(a, pods, count):
    now = time.monotonic()
    seen = set()
    for pod in pods:
        meta = pod["metadata"]
        key = uid(meta["uid"])
        require(key not in seen and not meta.get("deletionTimestamp"), "duplicate or terminating pod")
        seen.add(key)
        if key != a.probe_single:
            timing = a.probe_times.setdefault(key, dict(first_seen=now, ready_on_first=ready(pod)))
            if ready(pod):
                timing.setdefault("first_ready", now)
    require(len(seen) <= count and a.probe_times.keys() <= seen
            and (not a.probe_single or a.probe_single in seen), "probe pod replaced")


def _sample(a, count, observed):
    nodes, pods = _nodes(a), _pods(a, "probe")
    if count:
        _observe(a, pods, count)
        identities = {n["metadata"]["name"]: uid(n["metadata"]["uid"]) for n in nodes}
        require(len(identities) == len(nodes) <= count and observed.items() <= identities.items()
                and not any(n["metadata"].get("deletionTimestamp") for n in nodes),
                "unexpected or replaced probe nodes")
        observed.update(identities)
    return nodes, pods


def _scale(a, count):
    phase = "scale_" + str(count)
    a.probe_times = {}
    observed = {name: row[0] for name, row in a.probe_nodes.items()}
    start = time.monotonic()
    receipt = dict(start=_utc(), vmss=a.probe_vmss, count=count)
    try:
        pool = _idle(a)
        require(pool and pool["count"] == {1: 0, 50: 1, 0: 50}[count], "unexpected initial count")
        _vmss(a, phase)
        receipt["vmss"] = a.probe_vmss
        _mutate(a, "scale", pool, "--node-count", str(count), "--no-wait")
        while True:
            _within(start + 2400)
            pool = _pool(a, "show")
            _owned(a, pool)
            state = pool["provisioningState"]
            require(state in ("Succeeded", "Scaling", "Updating", "Creating"), "scale failed")
            if state == "Succeeded" and pool["count"] == count:
                success = time.monotonic()
                _within(start + 2400)
                receipt.update(arm_end=_utc(), seconds=success - start)
                break
            _sample(a, count, observed)
            a.sleep(4)
        while True:
            _within(success + 1200)
            nodes, pods = _sample(a, count, observed)
            if len(nodes) == count and all(map(ready, nodes)) and (count or not pods):
                a.probe_nodes = _identities(a, nodes) if count else {}
                _within(success + 1200)
                receipt.update(nodes=a.probe_nodes, ready_seconds=time.monotonic() - success)
                return dict(seconds=receipt["seconds"], count=count, ready_seconds=receipt["ready_seconds"])
            a.sleep(4)
    finally:
        receipt.update(end=_utc(), elapsed=time.monotonic() - start, timing=a.probe_times)
        a.record(phase, receipt)


def _logs(a, phase, pods):
    logs = {}
    for pod in pods:
        meta = pod["metadata"]
        key = uid(meta["uid"])
        status, = pod["status"]["containerStatuses"]
        require(status["name"] == "probe" and pod["spec"]["containers"][0]["image"] == a.image,
                "unexpected probe container")
        args = ("logs", "-n", a.probe_ns, meta["name"], "-c", "probe")
        if status["restartCount"] > 1:
            a.record(f"{phase}-{key}-gap", dict(unavailable_restarts=status["restartCount"] - 1))
        lines = []
        for suffix in ([("--previous",), ()] if status["restartCount"] else [()]):
            text = a.k(*args, *suffix)
            a.record(f"{phase}-{key}" + ("-previous" if suffix else ""), text)
            lines.extend(text.splitlines())
        logs[key] = [json.loads(line) for line in lines]
    return logs


def _prove(a, count):
    started = _utc()
    deadline = time.monotonic() + 1200
    phase = "pod_" + str(count)
    _vmss(a, phase)
    pool = _pool(a, "show")
    _owned(a, pool)
    require(pool["count"] == count and pool["provisioningState"] == "Succeeded", "pool changed")
    while True:
        _within(deadline)
        pods = _pods(a, "probe")
        _observe(a, pods, count)
        nodes = _nodes(a)
        require(_identities(a, nodes) == a.probe_nodes, "node identity changed")
        if len(pods) == count and all(map(ready, pods)):
            break
        a.sleep(4)
    require(_peer(a) == a.probe_peer, "peer changed")
    scope = dict(count=count, run=a.run, size=a.size, arch=a.arch, peer=a.probe_peer,
                 vmss=a.probe_vmss, single=a.probe_single, image_digest=a.probe_digest)
    logs = _logs(a, phase, pods)
    proof = evidence.verify_pod_phase(scope, nodes, pods, logs)
    current = _pods(a, "probe")
    _observe(a, current, count)
    require(len(current) == count and all(map(ready, current)), "pods changed during proof")
    require(_identities(a, _nodes(a)) == a.probe_nodes, "nodes changed during proof")
    names = {uid(p["metadata"]["uid"]): p["spec"]["nodeName"] for p in pods}
    for row in proof:
        records = logs[row["pod"]]
        row.update(name=names[row["pod"]], vmss=a.probe_vmss, instance=row["provider"].split("/")[-1],
                   failures=[r for r in records if r.get("ok") is not True], recovered=records[-1].get("utc"))
    times = list(a.probe_times.values())
    require(len(times) == (1 if count == 1 else 49), "wrong new pod count")
    censored = any(t["ready_on_first"] for t in times)
    seconds = None if censored else max(t["first_ready"] for t in times) - min(t["first_seen"] for t in times)
    a.record(phase, dict(proof=proof, timing=a.probe_times, seconds=seconds, start=started, end=_utc()))
    _within(deadline)
    if count == 1:
        a.probe_single = proof[0]["pod"]
    return dict(count=count, new=len(times), seconds=seconds, censored=censored)


def _teardown(a):
    pool = _idle(a, closing=True)
    if _namespace(a):
        a.k("delete", "namespace", a.probe_ns, "--wait=true", "--timeout=180s", write=True)
    require(_namespace(a) is None, "namespace remains")
    if pool:
        require(_idle(a, closing=True) == pool, "pool changed during cleanup")
        _mutate(a, "delete", pool)
    require(_idle(a) is None and not _nodes(a), "probe pool remains")
    _vmss(a, "teardown", absent=True)
    require(_namespace(a) is None, "namespace reappeared")
    result = dict(absent=True, utc=_utc(), monotonic=time.monotonic())
    a.record("teardown", result)
    return result


def step(arm, phase):
    """Execute one ordered phase; teardown is also allowed after partial failure."""
    a = arm
    try:
        if not hasattr(a, "probe_index"):
            a.probe_index = 0
            a.probe_ns = "sku-probe-" + uid(a.run)
            a.probe_ns_uid = a.probe_vmss = None
        if phase == "teardown":
            result = _teardown(a)
            a.probe_index = len(PHASES)
            return result
        require(a.probe_index < len(PHASES) and phase == PHASES[a.probe_index], "unexpected AKS phase")
        if phase == "prepare":
            result = _prepare(a)
        else:
            require(_namespace(a), "namespace disappeared")
            operation, count = phase.split("_")
            result = (_scale if operation == "scale" else _prove)(a, int(count))
        a.probe_index += 1
        return result
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError("malformed AKS phase evidence") from exc
