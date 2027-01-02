import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from live_cluster import close, deploy


class Arm:
    def __init__(self):
        run = uuid4()
        self.run = str(run)
        self.sub, self.tenant = str(uuid4()), str(uuid4())
        self.rg = "sku-probe-" + self.run
        self.managed = self.rg + "-nodes"
        self.cluster = "probe-" + run.hex[:16]
        self.region, self.system, self.version = "eastus2", "Standard_D4s_v5", "1.35.0"
        self.config = "private-config-" + self.run
        base = f"/subscriptions/{self.sub}/resourceGroups/"
        self.cluster_id = base + self.rg + "/providers/Microsoft.ContainerService/managedClusters/" + self.cluster
        common = dict(tags={"skuRun": self.run}, location=self.region, provisioningState="Succeeded")
        self.groups = {}
        self.group = dict(common, name=self.rg, id=base + self.rg)
        self.nodes = dict(common, name=self.managed, id=base + self.managed, managedBy=self.cluster_id)
        self.aks = dict(common, name=self.cluster, id=self.cluster_id, nodeResourceGroup=self.managed,
                        type="Microsoft.ContainerService/managedClusters", fqdn="test.azmk8s.io",
                        kubernetesVersion=self.version, enableRbac=True,
                        aadProfile=dict(managed=True, tenantId=self.tenant, enableAzureRbac=True))
        self.pool = dict(common, name="system", id=self.cluster_id + "/agentPools/system",
                         mode="System", count=1, vmSize=self.system, enableAutoScaling=True,
                         minCount=1, maxCount=3, nodeImageVersion="image", osSku="Ubuntu",
                         orchestratorVersion=self.version)
        kind = "Microsoft.Compute/virtualMachineScaleSets"
        name = "aks-system-12345678-vmss"
        self.resources = [dict(common, type=kind, name=name,
                               id=base + self.managed + "/providers/" + kind + "/" + name)]
        self.primary = []
        self.server = {"server": "https://test.azmk8s.io:443", "certificate-authority-data": "DATA+OMITTED"}
        self.user = {"exec": {"command": "kubelogin", "args": [
            "get-token", "--login", "azurecli", "--subscription", self.sub,
            "--server-id", "6dae42f8-4368-4678-94ff-3960e28e3630"]}}
        self.cfg = {"current-context": self.cluster,
                    "contexts": [{"name": self.cluster, "context": {"cluster": "c", "user": "u"}}],
                    "clusters": [{"name": "c", "cluster": self.server}],
                    "users": [{"name": "u", "user": self.user}]}
        self.calls, self.writes, self.receipts = [], [], {}
        self.sleep, self.k = Mock(), Mock(return_value="ok\n")
        self.cmd = Mock(side_effect=lambda *args: json.dumps(self.cfg) if args[0] == "kubectl" else "")
        self.error = self.lost = None

    def record(self, name, data):
        self.receipts[name] = json.loads(json.dumps(data))

    def az(self, *args, write=False):
        self.calls.append(args)
        if write:
            self.writes.append(args)
        if args[:2] == ("group", "exists"):
            return args[-1] in self.groups
        if args[:2] == ("group", "show"):
            name = args[-1]
            if name in self.groups:
                return self.groups[name]
            error = f"ERROR: (ResourceGroupNotFound) Resource group '{name}' could not be found."
            raise subprocess.CalledProcessError(3, args, stderr=self.error or error)
        if args[:2] == ("group", "create"):
            self.groups[self.rg] = self.group
        elif args[:2] == ("aks", "create"):
            self.groups[self.managed] = self.nodes
            self.primary = [self.aks]
        elif args[:2] == ("aks", "show"):
            return self.aks
        elif args[:3] == ("aks", "nodepool", "list"):
            return [self.pool]
        elif args[:3] == ("aks", "nodepool", "show"):
            return self.pool
        elif args[:2] == ("resource", "list"):
            return self.primary if args[-1] == self.rg else self.resources
        elif args[:2] == ("group", "delete"):
            assert "delete-intent" in self.receipts
            self.groups.clear()
        elif args[:2] != ("aks", "get-credentials"):
            raise AssertionError(args)
        if args[1] == self.lost:
            raise subprocess.TimeoutExpired(args, 60)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.a = Arm()
        unlink = patch.object(Path, "unlink", autospec=True)
        self.unlink = unlink.start()
        self.addCleanup(unlink.stop)

    def test_lifecycle(self):
        a = self.a
        deploy(a)
        create = a.writes[1]
        self.assertEqual(create[create.index("--kubernetes-version") + 1], a.version)
        self.assertNotIn("--node-image-version", create)
        self.assertIn("--enable-aad", create)
        self.assertIn("--enable-azure-rbac", create)
        self.assertNotIn("--aad-admin-group-object-ids", create)
        self.assertNotIn("--admin", next(c for c in a.calls if "get-credentials" in c))
        self.assertEqual(a.receipts["system-pool"]["nodeImageVersion"], "image")
        a.k.assert_called_once_with("get", "--raw=/readyz")
        self.assertEqual(self.unlink.call_count, 2)
        close(a)
        self.assertEqual(self.unlink.call_count, 3)
        self.assertEqual(a.writes[-1], ("group", "delete", "-n", a.rg, "--yes", "--no-wait"))
        self.assertEqual(len(a.receipts["absence"]), 2)
        a.sleep.assert_called_once_with(15)
        close(a)
        self.assertEqual(len(a.writes), 3)

    def test_collision_not_adopted(self):
        a = self.a
        a.groups[a.rg] = a.group
        with self.assertRaises(RuntimeError):
            deploy(a)
        with self.assertRaises(RuntimeError):
            close(a)
        self.assertFalse(a.writes)

    def test_partial_group_and_lost_delete(self):
        a = self.a
        a.lost = "create"
        with self.assertRaises(RuntimeError):
            deploy(a)
        a.lost = "delete"
        close(a)
        self.assertEqual(len(a.writes), 2)
        self.assertIn("delete-unconfirmed", a.receipts)

    def test_bad_credentials_never_reach_api(self):
        for change in (lambda a: a.user.update(token="x"),
                       lambda a: a.user["exec"].update(command="other"),
                       lambda a: a.user["exec"]["args"].extend(["--login", "spn"]),
                       lambda a: a.server.update(server="https://other"),
                       lambda a: a.server.update({"insecure-skip-tls-verify": True}),
                       lambda a: a.cfg["contexts"].append({})):
            a = Arm()
            change(a)
            with self.assertRaises(RuntimeError):
                deploy(a)
            a.k.assert_not_called()
            close(a)

    def test_policy_and_pool_mismatch(self):
        for change in (lambda a: a.aks["aadProfile"].update(enableAzureRbac=False),
                       lambda a: a.aks["aadProfile"].update(adminGroupObjectIDs=[str(uuid4())]),
                       lambda a: a.aks["aadProfile"].update(managed=False),
                       lambda a: a.aks["aadProfile"].update(tenantId=str(uuid4())),
                       lambda a: a.pool.update(count=0),
                       lambda a: a.pool.update(maxCount=4)):
            a = Arm()
            change(a)
            with self.assertRaises(RuntimeError):
                deploy(a)
            a.k.assert_not_called()

    def test_ownership_rechecked_before_delete(self):
        for change in (lambda a: a.nodes.update(managedBy="other"),
                       lambda a: a.group.update(tags={}),
                       lambda a: a.aks.update(nodeResourceGroup="other"),
                       lambda a: a.pool.update(provisioningState="Updating"),
                       lambda a: a.primary.append({}),
                       lambda a: a.resources.append({"type": "foreign"}),
                       lambda a: a.resources.clear(),
                       lambda a: a.groups.pop(a.rg)):
            a = Arm()
            deploy(a)
            change(a)
            with self.assertRaises(RuntimeError):
                close(a)
            self.assertEqual(len(a.writes), 2)

    def test_deleting_observed_only(self):
        a = self.a
        deploy(a)
        a.group.update(provisioningState="Deleting")
        a.sleep.side_effect = lambda seconds: a.groups.clear()
        close(a)
        self.assertEqual(len(a.writes), 2)

    def test_disappearance_between_reads_requires_two_new_proofs(self):
        a = self.a
        deploy(a)
        original = a.az
        stale = [True]

        def read(*args, **kwargs):
            if args == ("group", "exists", "-n", a.rg) and getattr(a, "_deleting", False) and stale:
                return stale.pop()
            return original(*args, **kwargs)

        a.az = read
        close(a)
        self.assertEqual(a.sleep.call_count, 2)
        self.assertEqual(len(a.receipts["absence"]), 2)
        self.assertEqual(len(a.writes), 3)

    def test_not_found_must_match_group(self):
        for error in ("Forbidden", "ResourceGroupNotFound",
                      "(ResourceGroupNotFound) Resource group 'other' could not be found."):
            a = Arm()
            a.error = error
            with self.assertRaises(RuntimeError):
                close(a)
            self.assertNotIn("absence", a.receipts)
