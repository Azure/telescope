import json
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import campaign as c


class CampaignTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sub = str(uuid4())
        self.policy = dict(enabled=True, subscriptions={self.sub: ["westus2"]},
                           query=str(uuid4()), reviewer=str(uuid4()), lockAccount="testlock",
                           adminGroup=str(uuid4()), images={"x64": "registry/python@sha256:" + "a"*64})
        self.plan = dict(subscription=self.sub, target="Standard_E2s_v5", control="Standard_D2s_v5",
                         system="Standard_D4s_v5", arch="x64", tenant=str(uuid4()),
                         region="westus2", version="1.35.0")
        self.request = dict(subscription=self.sub, skuFamilies=["Esv5", "Esv6"])
        self.lease = c.Lease(self.policy)
        self.calls = []
        self.fail = None

        def step(a, phase):
            self.calls.append((a.role, a.round, phase))
            if phase == self.fail:
                raise TimeoutError()

        for obj, name, value in [
            (c, "command", Mock(return_value="[]")), (c, "snapshot", Mock(return_value=(1, self.request))),
            (c.live_plan, "select", Mock(return_value=self.plan)), (c.live_plan, "recheck", Mock()),
            (c.live_phases, "step", step), (c.live_cluster, "deploy", Mock(return_value=None)),
            (c.live_cluster, "close", Mock(return_value=None)), (c.STOP, "wait", Mock()),
            (c.signal, "signal", Mock()), (c.os, "umask", Mock()), (c, "print", Mock())
        ]:
            p = patch.object(obj, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def family(self):
        c.family_run(17, self.policy["reviewer"], 1, self.request, "Esv5", self.policy,
                     self.lease, self.root, time.monotonic() + 72000)

    def test_three_pairs_in_order(self):
        self.family()
        for role in ("target", "control"):
            self.assertEqual([(r, p) for arm, r, p in self.calls if arm == role],
                             [(r, p) for r in (1, 2, 3) for p in
                              ("prepare", "scale_1", "pod_1", "scale_50", "pod_50", "scale_0", "teardown")])
        self.assertEqual(c.live_plan.recheck.call_count, 3)
        self.assertEqual(c.live_cluster.close.call_count, 2)
        self.assertFalse(self.lease.pending)

    def test_timeout_still_cleans_both(self):
        self.fail = "pod_1"
        with self.assertRaises((TimeoutError, InterruptedError)):
            self.family()
        self.assertEqual(sum(p == "teardown" for _, _, p in self.calls), 2)
        self.assertFalse(any(r > 1 or p == "scale_50" for _, r, p in self.calls))
        self.assertEqual(c.live_cluster.close.call_count, 2)

    def test_failed_cleanup_holds_lock(self):
        c.live_cluster.close.side_effect = RuntimeError("unconfirmed")
        with self.assertRaises(RuntimeError), self.lease:
            self.family()
        self.assertTrue(self.lease.pending)
        self.assertFalse(any("release" in call.args[0] for call in c.command.call_args_list))

    def test_existing_inventory_blocks_setup(self):
        c.command.return_value = '[{"name":"sku-probe-leftover"}]'
        with self.assertRaises(RuntimeError):
            self.family()
        c.live_cluster.deploy.assert_not_called()

    def test_query_dispatches_only_eligible_families(self):
        env = dict(AKS_SKU_POLICY=json.dumps(self.policy), AKS_SKU_EVIDENCE=str(self.root / "logs"))
        rows = [dict(item=17, status="candidate"), dict(item=22, status="skip")]
        with patch.dict(os.environ, env), patch.object(c.shutil, "which", return_value="tool"), \
                patch.object(c.board, "verify_reviewer", return_value=self.policy["reviewer"]), \
                patch.object(c.board, "inspect_query", return_value=dict(items=rows)):
            c.run(self.policy["query"], self.policy["reviewer"])
        self.assertEqual([call.args[2] for call in c.live_plan.select.call_args_list], ["Esv5", "Esv6"])
        self.assertEqual(len(self.calls), 2 * 3 * 2 * 7)
