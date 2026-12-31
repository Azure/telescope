import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import live_phases as live


def identifier(i):
    return str(UUID(int=i))


READY = [dict(type="Ready", status="True")]


class Arm:
    run, sub = identifier(1), identifier(2)
    rg, managed, cluster = "group", "nodes", "aks"
    cluster_id = f"/subscriptions/{sub}/resourceGroups/group/providers/Microsoft.ContainerService/managedClusters/aks"
    size, arch = "Standard_D2_v5", "x64"
    image = "python@" + "sha256:" + "a" * 64

    def __init__(self):
        self.writes, self.receipts = [], {}
        self.namespace = None
        self.system = dict(name="system", mode="System", count=1, provisioningState="Succeeded")
        self.pools = [self.system]
        self.pool = dict(name="probe", id=self.cluster_id + "/agentPools/probe", mode="User",
                         provisioningState="Succeeded", tags=dict(skuRun=self.run), count=0,
                         enableAutoScaling=False, osDiskType="Managed", osSku="Ubuntu", vmSize=self.size)
        storage = dict(osDisk=dict(managedDisk={}), imageReference=dict(id="image"))
        self.vm = dict(tags={"skuRun": self.run, "aks-managed-poolName": "probe"},
                       sku=dict(name=self.size), virtualMachineProfile=dict(storageProfile=storage),
                       id=f"/subscriptions/{self.sub}/resourceGroups/nodes/providers/Microsoft.Compute/"
                          "virtualMachineScaleSets/test")
        self.pending = False
        self.sleep = Mock()
        self.sleep.side_effect = self.wake

    def wake(self, seconds):
        if not self.pending:
            raise AssertionError("unexpected poll")
        self.pending = False

    def record(self, name, value):
        self.receipts[name] = json.loads(json.dumps(value))

    def az(self, *args, write=False):
        if write:
            self.writes.append(args)
        if args[:2] == ("aks", "show"):
            return dict(id=self.cluster_id, tags=dict(skuRun=self.run), nodeResourceGroup=self.managed,
                        provisioningState="Succeeded")
        if args[:2] == ("vmss", "list"):
            return [self.vm] if len(self.pools) == 2 else []
        op = args[2]
        if op == "list":
            return self.pools
        if op == "show":
            return self.pool
        assert write
        if op == "add":
            self.pools.append(self.pool)
        elif op == "scale":
            self.pool["count"] = int(args[args.index("--node-count") + 1])
            self.pending = self.pool["count"] == 50
        elif op == "delete":
            self.pools.remove(self.pool)
        else:
            raise AssertionError(args)

    def node(self, i):
        labels = {live.POOL: "probe" if i else "system", "node.kubernetes.io/instance-type": self.size}
        return dict(metadata=dict(name=f"n{i}", labels=labels, uid=identifier(100+i)),
                    spec=dict(providerID=f"azure://{self.vm['id']}/virtualMachines/{i}"),
                    status=dict(conditions=READY, nodeInfo=dict(architecture="amd64", bootID=identifier(200+i))))

    def pod(self, i):
        role = "probe" if i else "peer"
        status = dict(name=role, ready=True, imageID=self.image, restartCount=int(i == 1))
        return dict(metadata=dict(name=f"p{i}", uid=identifier(300+i), labels=dict(role=role, run=self.run)),
                    spec=dict(nodeName=f"n{i}", containers=[dict(name=role, image=self.image)]),
                    status=dict(conditions=[] if self.pending and i > 1 else READY,
                                podIP="10.0.0.1", containerStatuses=[status]))

    def k(self, *args, write=False, stdin=None):
        if write:
            self.writes.append(args)
            if args[0] == "delete":
                self.namespace = None
                return ""
            obj = json.loads(stdin)
            if obj["kind"] == "Namespace":
                obj["metadata"]["uid"] = identifier(5)
                self.namespace = obj
            return json.dumps(obj)
        if args[0] == "logs":
            if "--previous" in args:
                return json.dumps(dict(node="n1", ok=False, dns=False, error="DNS", utc="before"))
            return json.dumps(dict(node="n" + args[3][1:], ok=True, dns=True, https=True, peer="n0",
                                   ram=4194304, cpu=333328333350000, utc="after"))
        kind = args[1]
        if kind == "namespace":
            return json.dumps(self.namespace) if self.namespace else ""
        indices = range(1, self.pool["count"] + 1)
        if kind == "nodes":
            return json.dumps(dict(items=[self.node(i) for i in indices]))
        if kind == "pods":
            peer = args[args.index("-l")+1].endswith("role=peer")
            return json.dumps(dict(items=[self.pod(0)] if peer else [self.pod(i) for i in indices]))
        address = dict(ip="10.0.0.1", targetRef=dict(uid=identifier(300)))
        return json.dumps({
            "deployment": dict(metadata=dict(generation=2), spec=dict(replicas=1),
                               status=dict(observedGeneration=2, readyReplicas=1)),
            "node": self.node(0), "service": dict(spec=dict(type="ClusterIP", clusterIP="10.0.0.2")),
            "endpoints": dict(subsets=[dict(addresses=[address])])
        }[kind])


class PhaseTests(unittest.TestCase):
    def setUp(self):
        self.a = Arm()

    def test_full_sequence(self):
        a = self.a
        results = {phase: live.step(a, phase) for phase in live.PHASES + ("teardown",)}
        json.dumps(results)
        self.assertIsNone(results["pod_1"]["seconds"])
        self.assertFalse(results["pod_50"]["censored"])
        self.assertEqual(49, results["pod_50"]["new"])
        self.assertNotIn(identifier(301), a.receipts["pod_50"]["timing"])
        row = a.receipts["pod_50"]["proof"][0]
        self.assertEqual(("1", "DNS", "after"), (row["instance"], row["failures"][0]["error"], row["recovered"]))
        self.assertEqual(a.vm["id"], a.receipts["scale_0"]["vmss"])
        self.assertEqual([a.system], a.pools)
        self.assertIsNone(a.namespace)
        self.assertEqual(["1", "50", "0"], [w[w.index("--node-count")+1] for w in a.writes
                                             if w[:3] == ("aks", "nodepool", "scale")])

    def test_generated_workloads(self):
        live.step(self.a, "prepare")
        _, service, peer, probe = self.a.receipts["workload"]["items"]
        self.assertEqual("ClusterIP", service["spec"]["type"])
        for obj, pool in ((peer, "system"), (probe, "probe")):
            spec = obj["spec"]["template"]["spec"]
            self.assertEqual(pool, spec["nodeSelector"][live.POOL])
            self.assertFalse(spec["automountServiceAccountToken"])
            container, = spec["containers"]
            self.assertEqual(self.a.image, container["image"])
            compile(container["command"][-1], pool, "exec")

    def test_probe_checks_with_no_network(self):
        with patch.dict("os.environ", NODE="n1"), patch("socket.gethostbyname", return_value="10.0.0.2"), \
                patch("http.client.HTTPConnection") as peer, patch("http.client.HTTPSConnection") as tls, \
                patch("builtins.print") as output, patch("time.sleep", side_effect=AssertionError):
            for mock, data in ((peer, b"n0"), (tls, b"x")):
                response = mock.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = data
            exec(live.CHECKS, {})
            result = json.loads(output.call_args.args[0])
            self.assertTrue(result["ok"])
            tls.return_value.request.assert_called_once_with("GET", "/robots.txt")

    def test_reject_preexisting_or_replaced_namespace(self):
        a = self.a
        a.namespace = dict(metadata=dict(name="foreign", uid=identifier(8)))
        with self.assertRaises(ValueError):
            live.step(a, "prepare")
        self.assertFalse(a.writes)
        a.namespace = None
        live.step(a, "prepare")
        a.namespace["metadata"]["uid"] = identifier(9)
        before = list(a.writes)
        with self.assertRaises(ValueError):
            live.step(a, "teardown")
        self.assertEqual(before, a.writes)

    def test_foreign_pool_blocks_teardown(self):
        live.step(self.a, "prepare")
        self.a.pool["tags"]["skuRun"] = identifier(999)
        with self.assertRaises(ValueError):
            live.step(self.a, "teardown")
        self.assertIsNotNone(self.a.namespace)

    def test_bad_vmss_blocks_scale(self):
        live.step(self.a, "prepare")
        self.a.vm["virtualMachineProfile"]["storageProfile"]["osDisk"]["diffDiskSettings"] = {"option": "Local"}
        with self.assertRaises(ValueError):
            live.step(self.a, "scale_1")
        self.assertEqual(0, self.a.pool["count"])

    def test_reject_replacement(self):
        for phase in live.PHASES[:3]:
            live.step(self.a, phase)
        self.a.probe_single = identifier(999)
        with self.assertRaisesRegex(ValueError, "replaced"):
            live.step(self.a, "scale_50")

    def test_failed_proof_never_advances(self):
        a = self.a
        live.step(a, "prepare")
        live.step(a, "scale_1")
        with patch.object(live, "_logs", return_value={}):
            with self.assertRaisesRegex(ValueError, "logs"):
                live.step(a, "pod_1")
        with self.assertRaises(ValueError):
            live.step(a, "scale_50")

    def test_unknown_write_not_retried(self):
        with patch.object(live, "_pool", side_effect=RuntimeError("timeout")) as command:
            with self.assertRaises(RuntimeError):
                live._mutate(self.a, "add", None)
            self.assertEqual(1, command.call_count)
