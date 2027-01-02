"""Single-use AKS arm. Keep the user config only until the caller closes the arm."""

import json
import os
import re
import subprocess
import time
from pathlib import Path
from uuid import UUID


def _require(ok, message):
    if not ok:
        raise RuntimeError(message)


def _group_id(a, name):
    return f"/subscriptions/{a.sub}/resourceGroups/{name}"


def _scope(a):
    run = UUID(a.run)
    for guid in (a.sub, a.tenant):
        _require(str(UUID(guid)) == guid.lower(), "invalid arm GUID")
    cid = _group_id(a, a.rg) + "/providers/Microsoft.ContainerService/managedClusters/" + a.cluster
    _require(str(run) == a.run and a.rg == "sku-probe-" + a.run
             and a.managed == a.rg + "-nodes" and a.cluster == "probe-" + run.hex[:16]
             and a.cluster_id.lower() == cid.lower(), "invalid arm scope")
    return (a.run, a.sub, a.region, a.cluster_id, a.system, a.config, a.tenant, a.version)


def _state(obj):
    return obj.get("provisioningState") or (obj.get("properties") or {}).get("provisioningState")


def _identity(a, obj, rid, name):
    _require(obj["id"].lower() == rid.lower() and obj["name"] == name
             and obj["location"].lower() == a.region.lower()
             and obj["tags"]["skuRun"] == a.run, "resource ownership mismatch")


def _group(a, name):
    g = a.az("group", "show", "-n", name)
    _identity(a, g, _group_id(a, name), name)
    if name == a.managed:
        _require(g["managedBy"].lower() == a.cluster_id.lower(), "unlinked node group")
    else:
        _require(not g.get("managedBy"), "unexpected primary owner")
    state = _state(g)
    _require(state in ("Succeeded", "Deleting", "Creating", "Updating", "Failed"),
             "unknown group state")
    return state


class _Pending(RuntimeError):
    """A known operation still needs read-only reconciliation."""


def _terminal(obj, closing):
    state = _state(obj)
    if closing and state in ("Creating", "Updating", "Scaling", "Deleting"):
        raise _Pending()
    _require(state == "Succeeded" or (closing and state in ("Failed", "Canceled")),
             "unknown or unsuccessful operation")


def _cluster(a, closing=False):
    c = a.az("aks", "show", "-g", a.rg, "-n", a.cluster)
    _identity(a, c, a.cluster_id, a.cluster)
    _require(c["nodeResourceGroup"] == a.managed, "wrong node group")
    _terminal(c, closing)
    pools = a.az("aks", "nodepool", "list", "-g", a.rg, "--cluster-name", a.cluster)
    _require(isinstance(pools, list), "missing pool inventory")
    if closing and _state(c) != "Succeeded" and not pools:
        return c
    _require(len(pools) == 1 and pools[0]["name"] == "system", "unexpected pools")
    p = a.az("aks", "nodepool", "show", "-g", a.rg, "--cluster-name", a.cluster,
             "-n", "system")
    for pool in (pools[0], p):
        _require(pool["id"].lower() == a.cluster_id.lower() + "/agentpools/system"
                 and pool["name"] == "system" and pool["mode"] == "System"
                 and pool["vmSize"] == a.system and pool["tags"]["skuRun"] == a.run,
                 "unexpected system pool")
        _terminal(pool, closing)
    if not closing:
        aad = c["aadProfile"]
        _require(aad["managed"] is True and aad["tenantId"].lower() == a.tenant.lower()
                 and aad.get("adminGroupObjectIDs") in (None, [])
                 and aad["enableAzureRbac"] is True and c["enableRbac"] is True
                 and c["kubernetesVersion"] == a.version
                 and c.get("currentKubernetesVersion", a.version) == a.version,
                 "unexpected cluster version or access policy")
        version = p.get("currentOrchestratorVersion") or p["orchestratorVersion"]
        _require(type(p["count"]) is int and 1 <= p["count"] <= 3
                 and p["enableAutoScaling"] is True and p["minCount"] == 1
                 and p["maxCount"] == 3 and p["nodeImageVersion"] and p["osSku"]
                 and version == a.version, "unexpected system pool profile")
        a.record("system-pool", {"id": p["id"], "nodeImageVersion": p["nodeImageVersion"],
                                 "osSku": p["osSku"], "kubernetesVersion": version})
    return c


def _check_config(a, cfg, fqdn):
    context, = cfg["contexts"]
    cluster, = cfg["clusters"]
    user, = cfg["users"]
    target = context["context"]
    tls = cluster["cluster"]
    _require(cfg["current-context"] == context["name"] == a.cluster
             and target["cluster"] == cluster["name"] and target["user"] == user["name"]
             and re.fullmatch(r"[a-zA-Z0-9.-]+", fqdn)
             and tls["server"].lower() in ("https://" + fqdn.lower(), "https://" + fqdn.lower() + ":443")
             and tls.get("insecure-skip-tls-verify", False) is False
             and tls["certificate-authority-data"] and not tls.get("certificate-authority")
             and not tls.get("tls-server-name") and not tls.get("proxy-url"), "unsafe API target")
    login = user["user"]["exec"]
    _require(set(user["user"]) == {"exec"} and login["command"] == "kubelogin"
             and not login.get("env") and login["args"][0] == "get-token", "unsafe user")
    allowed = {"--login": "azurecli", "--subscription": a.sub, "--tenant-id": a.tenant,
               "--environment": "AzurePublicCloud",
               "--server-id": "6dae42f8-4368-4678-94ff-3960e28e3630",
               "--client-id": "80faf920-1908-4b52-b5ef-a8e7bedfc67a"}
    seen = set()
    args = iter(login["args"][1:])
    for flag in args:
        flag = "--login" if flag == "-l" else flag
        _require(flag not in seen, "duplicate kubelogin option")
        seen.add(flag)
        if flag != "--disable-environment-override":
            _require(flag in allowed and next(args, None) == allowed[flag], "unsafe kubelogin option")
    # The azurecli converter does not persist the SPN-only environment flag.
    _require({"--login", "--subscription", "--server-id"} <= seen,
             "unscoped kubelogin")


def _credentials(a, fqdn):
    _require(not os.path.lexists(a.config), "config collision")
    a._user_file = Path(a.config)
    a.az("aks", "get-credentials", "-g", a.rg, "-n", a.cluster, "--file", a.config,
         "--context", a.cluster, "--format", "exec")
    a.cmd("kubelogin", "convert-kubeconfig", "--kubeconfig", a.config, "--context", a.cluster,
          "--login", "azurecli", "--subscription", a.sub, "--disable-environment-override")
    cfg = a.cmd("kubectl", "--kubeconfig", a.config, "config", "view", "-o", "json")
    _check_config(a, json.loads(cfg), fqdn)
    _require(a.k("get", "--raw=/readyz").strip() == "ok", "cluster not ready")


def _remove(path):
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise RuntimeError("credential cleanup failed") from exc
        _require(not os.path.lexists(path), "credential cleanup failed")


def deploy(arm):
    """Create once; the caller must always close, including on setup failure."""
    a = arm
    _require(not hasattr(a, "_live_scope"), "arm already used")
    try:
        a._live_scope = _scope(a)
        key = Path(a.config + ".rsa")
        pub = Path(str(key) + ".pub")
        _require(not any(os.path.lexists(p) for p in (key, pub, a.config)), "credential collision")
        tag = "skuRun=" + a.run
        a.record("setup-intent", {"primary": _group_id(a, a.rg), "managed": _group_id(a, a.managed),
                                  "cluster": a.cluster_id, "tag": tag})
        for name in (a.rg, a.managed):
            _require(a.az("group", "exists", "-n", name) is False, "group collision")
        a._group_attempted = True
        a.az("group", "create", "-n", a.rg, "-l", a.region, "--tags", tag, write=True)
        _require(_group(a, a.rg) == "Succeeded", "group not ready")
        try:
            a.cmd("ssh-keygen", "-q", "-t", "rsa", "-b", "3072", "-N", "", "-f", str(key))
            a._cluster_attempted = True
            a.az("aks", "create", "-g", a.rg, "-n", a.cluster, "-l", a.region,
                 "--kubernetes-version", a.version, "--node-resource-group", a.managed,
                 "--nodepool-name", "system", "--node-count", "1", "--node-vm-size", a.system,
                 "--enable-cluster-autoscaler", "--min-count", "1", "--max-count", "3",
                 "--vm-set-type", "VirtualMachineScaleSets", "--network-plugin", "azure",
                 "--network-plugin-mode", "overlay", "--load-balancer-sku", "standard",
                 "--enable-managed-identity", "--ssh-key-value", str(pub), "--enable-aad",
                 "--enable-azure-rbac", "--tags", tag,
                 "--nodepool-tags", tag, write=True)
        finally:
            try:
                _remove(key)
            finally:
                _remove(pub)
        _require(_group(a, a.rg) == _group(a, a.managed) == "Succeeded", "groups not ready")
        cluster = _cluster(a)
        a._inventory = _inventory(a, cluster)
        _credentials(a, cluster["fqdn"])
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OSError, subprocess.SubprocessError) as exc:
        _remove(getattr(a, "_user_file", None))
        raise RuntimeError("AKS setup failed") from exc


def _inventory(a, cluster):
    """Only the AKS default networking, kubelet identity and system scale set."""
    primary = a.az("resource", "list", "-g", a.rg)
    _require(isinstance(primary, list) and len(primary) == int(cluster is not None),
             "unknown primary inventory")
    if cluster is None:
        return frozenset()
    _identity(a, primary[0], a.cluster_id, a.cluster)
    _require(primary[0]["type"].lower() == "microsoft.containerservice/managedclusters"
             and _state(primary[0]) in (None, _state(cluster)),
             "unexpected primary type")
    expected = {
        "microsoft.compute/virtualmachinescalesets": r"aks-system-\d+-vmss",
        "microsoft.network/virtualnetworks": r"aks-vnet-\d+",
        "microsoft.network/networksecuritygroups": r"aks-agentpool-\d+-nsg",
        "microsoft.network/loadbalancers": "kubernetes",
        "microsoft.network/publicipaddresses": r"[0-9a-f-]{36}",
        "microsoft.managedidentity/userassignedidentities": a.cluster + "-agentpool",
    }
    nodes = a.az("resource", "list", "-g", a.managed)
    _require(isinstance(nodes, list), "missing node inventory")
    identity = (cluster.get("identityProfile") or {}).get("kubeletidentity") or {}
    lb = (cluster.get("networkProfile") or {}).get("loadBalancerProfile") or {}
    linked = {ip["id"].lower() for ip in lb.get("effectiveOutboundIPs") or []}
    if identity.get("resourceId"):
        linked.add(identity["resourceId"].lower())
    found = set()
    for obj in nodes:
        kind = obj["type"].lower()
        name = obj["name"].lower()
        rid = _group_id(a, a.managed) + "/providers/" + kind + "/" + name
        tags = obj.get("tags") or {}
        if _state(obj) is not None:
            _require(_state(obj) == "Succeeded", "node resource operation pending")
        _require(kind in expected and re.fullmatch(expected[kind], name)
                 and kind not in found and obj["id"].lower() == rid.lower()
                 and obj["location"].lower() == a.region.lower()
                 and tags.get("skuRun", a.run) == a.run
                 and tags.get("aks-managed-cluster-name", a.cluster) == a.cluster
                 and tags.get("aks-managed-cluster-rg", a.rg) == a.rg
                 and (tags.get("skuRun") == a.run or
                      (tags.get("aks-managed-cluster-name") == a.cluster
                       and tags.get("aks-managed-cluster-rg") == a.rg)
                      or rid.lower() in linked),
                 "foreign managed resource")
        found.add(kind)
    if _state(cluster) == "Succeeded":
        _require("microsoft.compute/virtualmachinescalesets" in found, "missing system VMSS")
    return frozenset(obj["id"].lower() for obj in nodes)


def _presence(a, name):
    exists = a.az("group", "exists", "-n", name)
    _require(type(exists) is bool, "ambiguous group existence")
    try:
        if exists:
            return _group(a, name)
        a.az("group", "show", "-n", name)
    except subprocess.CalledProcessError as exc:
        error = exc.stderr or ""
        if re.fullmatch(r"(?:ERROR: )?\(ResourceGroupNotFound\) Resource group ['\"]"
                        + re.escape(name) + r"['\"] could not be found\."
                        + r"(?:\s+Code: ResourceGroupNotFound\s+Message: Resource group ['\"]"
                        + re.escape(name) + r"['\"] could not be found\.)?", error.strip(), re.I):
            if exists:
                # Deletion completed between reads. This is not an absence proof.
                if getattr(a, "_deleting", False):
                    return "Deleting"
                raise RuntimeError("group disappeared before deletion") from exc
            return None
    raise RuntimeError("unconfirmed group absence")


def _authorize_delete(a, managed, deadline):
    _require(getattr(a, "_group_attempted", False), "group not created by this arm")
    if managed is None:
        if getattr(a, "_cluster_attempted", False):
            try:
                a.az("aks", "show", "-g", a.rg, "-n", a.cluster)
            except subprocess.CalledProcessError as exc:
                expected = (f"The Resource 'Microsoft.ContainerService/managedClusters/{a.cluster}'"
                            f" under resource group '{a.rg}' was not found.")
                _require((exc.stderr or "").removeprefix("ERROR: ").lower().startswith(
                    "(resourcenotfound) " + expected.lower()), "unresolved cluster creation")
            else:
                raise RuntimeError("missing managed group")
        _inventory(a, None)
    else:
        _require(managed == "Succeeded" and getattr(a, "_cluster_attempted", False),
                 "unexpected managed group")
        cluster = _cluster(a, closing=True)
        ids = _inventory(a, cluster)
        _require(ids == getattr(a, "_inventory", ids), "changed node inventory")
    _require(time.monotonic() < deadline, "cleanup deadline")
    a.record("delete-intent", {"id": _group_id(a, a.rg), "run": a.run})
    a._deleting = True
    try:
        a.az("group", "delete", "-n", a.rg, "--yes", "--no-wait", write=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # A lost response does not justify another submission.
        a.record("delete-unconfirmed", {"id": _group_id(a, a.rg)})


def close(arm):
    """Observe deletion and require two independent dual-group absence rounds."""
    a = arm
    try:
        _remove(getattr(a, "_user_file", None))
        scope = _scope(a)
        _require(scope == getattr(a, "_live_scope", scope), "arm scope changed")
        a._live_scope = scope
        deadline = time.monotonic() + 2400
        proofs = []
        for attempt in range(161):
            primary, managed = (_presence(a, name) for name in (a.rg, a.managed))
            if primary is None and managed is None:
                a._observed_absent = True
                proofs.append({"time": time.time(), "subscription": a.sub, "groups": [
                    {"name": n, "exists": False, "show": "ResourceGroupNotFound"}
                    for n in (a.rg, a.managed)]})
                if len(proofs) == 2 and time.monotonic() <= deadline:
                    a.record("absence", proofs)
                    return
            else:
                _require(not getattr(a, "_observed_absent", False), "group reappeared")
                if primary == "Deleting":
                    a._deleting = True
                if not getattr(a, "_deleting", False):
                    _require(primary in ("Succeeded", "Creating", "Updating"),
                             "primary not ready for cleanup")
                    if primary == "Succeeded" and managed not in ("Creating", "Updating"):
                        try:
                            _authorize_delete(a, managed, deadline)
                        except _Pending:
                            pass
                        else:
                            continue
            if attempt == 160 or time.monotonic() + 15 > deadline:
                break
            a.sleep(15)
        raise RuntimeError("group deletion audit pending")
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError,
            OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("AKS cleanup not proven") from exc
