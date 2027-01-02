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
        self.sub = c.board.ONBOARDING_SUBSCRIPTION
        self.policy = dict(query=str(uuid4()), reviewer=str(uuid4()),
                           images={"x64": "registry/python@sha256:" + "a"*64})
        self.plan = dict(subscription=self.sub, target="Standard_E2s_v5", control="Standard_D2s_v5",
                         system="Standard_D4s_v5", arch="x64", tenant=str(uuid4()),
                         region="westus2", version="1.35.0")
        self.request = dict(subscription=self.sub, skuFamilies=["Esv5", "Esv6"])
        self.env = dict(AKS_VM_PROBE_X64=self.policy["images"]["x64"],
                        AKS_VERSION=self.plan["version"], AKS_SYSTEM_SKUS=self.plan["system"],
                        AKS_CONTROL_SKUS=self.plan["control"], AKS_SKU_EVIDENCE=str(self.root / "logs"))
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
                     self.root, time.monotonic() + 72000)

    def test_manual_handoff(self):
        data = dict(item=17, revision=3, exported=int(time.time()), query=self.policy["query"],
                    reviewer=self.policy["reviewer"], request=dict(self.request, regions=["eastus2"],
                    skuFamilies=["Dsv5"], maxAvailableQuota=500, dependencyDueDate="2030-01-01"))
        with patch.dict(os.environ, dict(self.env, SKU_RUN_REASON="Manual",
                                        SKU_MANUAL_REQUEST=c.json.dumps(data)), clear=True), \
                patch.object(c.shutil, "which", return_value="tool"), \
                patch.object(c, "connection_tenant", return_value=self.plan["tenant"]), \
                patch.object(c.board, "az_rest", side_effect=AssertionError("unexpected Boards request")):
            c.run(data["query"], data["reviewer"])
            c.snapshot.assert_not_called()
            self.assertEqual(len(self.calls), 42)
            for change in (dict(exported=1), dict(reviewer=str(uuid4())),
                           dict(request=dict(data["request"], subscription=str(uuid4())))):
                with self.assertRaises(c.board.BoardsError):
                    c.board.manual_input(c.json.dumps(dict(data, **change)), data["query"], data["reviewer"])
            os.environ["SKU_RUN_REASON"] = "Schedule"
            with self.assertRaises(c.board.BoardsError):
                c.board.manual_input(c.json.dumps(data), data["query"], data["reviewer"])

    def test_three_pairs_in_order(self):
        self.family()
        for role in ("target", "control"):
            self.assertEqual([(r, p) for arm, r, p in self.calls if arm == role],
                             [(r, p) for r in (1, 2, 3) for p in
                              ("prepare", "scale_1", "pod_1", "scale_50", "pod_50", "scale_0", "teardown")])
        self.assertEqual(c.live_plan.recheck.call_count, 3)
        self.assertEqual(c.live_cluster.close.call_count, 2)

    def test_timeout_still_cleans_both(self):
        self.fail = "pod_1"
        with self.assertRaises((TimeoutError, InterruptedError)):
            self.family()
        self.assertEqual(sum(p == "teardown" for _, _, p in self.calls), 2)
        self.assertFalse(any(r > 1 or p == "scale_50" for _, r, p in self.calls))
        self.assertEqual(c.live_cluster.close.call_count, 2)

    def test_cleanup_does_not_hide_preflight_failure(self):
        c.live_plan.recheck.side_effect = c.live_plan.PlanError("control quota")
        c.live_cluster.close.side_effect = RuntimeError("unconfirmed")
        with self.assertRaises(c.CleanupPending):
            self.family()
        first = next(c.json.loads(call.args[0]) for call in c.print.call_args_list
                     if '"phase": "preflight"' in call.args[0])
        self.assertEqual((first["round"], first["reason"]), (1, "control quota"))
        self.assertFalse(self.calls)
        self.assertEqual(c.live_cluster.close.call_count, 2)

    def test_failed_cleanup_stops_before_second_family(self):
        c.live_cluster.close.side_effect = RuntimeError("unconfirmed")
        with self.assertRaises(c.CleanupPending):
            self.run_query()
        self.assertEqual(c.live_plan.select.call_count, 1)
        self.assertEqual(c.live_cluster.close.call_count, 2)

    def test_preflight_error_names_read_without_raw_stderr(self):
        c.command.side_effect = c.subprocess.CalledProcessError(
            1, "az", stderr="AuthorizationFailed private details")
        with self.assertRaises(c.subprocess.CalledProcessError):
            self.family()
        c.print.assert_called_once_with("Azure preflight failed: group list (exit 1: AuthorizationFailed)",
                                        flush=True)
        c.live_cluster.deploy.assert_not_called()

    def test_existing_inventory_blocks_setup(self):
        c.command.return_value = '[{"name":"sku-probe-leftover"}]'
        with self.assertRaises(RuntimeError):
            self.family()
        c.live_cluster.deploy.assert_not_called()

    def test_missing_settings_block_before_network(self):
        with patch.dict(os.environ, {"AKS_VERSION": "$(AKS_VERSION)"}, clear=True), \
                patch.object(c.board, "verify_reviewer") as verify:
            with self.assertRaisesRegex(c.ConfigurationError, "AKS_VERSION"):
                c.run(self.policy["query"], self.policy["reviewer"])
            verify.assert_not_called()
            c.command.assert_not_called()

    def test_invalid_settings(self):
        for key, bad in (("CONFIGURED_BOARDS_REVIEWER_ID", "bad"), ("AKS_VM_PROBE_X64", "registry/python:latest")):
            with self.subTest(key=key), self.assertRaisesRegex(c.ConfigurationError, key):
                c.settings(self.policy["query"], self.policy["reviewer"], dict(self.env, **{key: bad}))

    def test_invalid_query_fails_before_network(self):
        with patch.dict(os.environ, self.env, clear=True):
            with self.assertRaisesRegex(c.ConfigurationError, "adoQueryId"):
                c.run("bad", self.policy["reviewer"])
            c.command.assert_not_called()

    def test_later_mismatch_stops_entire_batch_before_deployment(self):
        rows = [dict(item=17, status="candidate"),
                dict(item=22, status="blocked", reason="SubscriptionMismatch")]
        with patch.dict(os.environ, self.env, clear=True), patch.object(c.shutil, "which", return_value="tool"), \
                patch.object(c, "connection_tenant", return_value=self.plan["tenant"]), \
                patch.object(c.board, "verify_reviewer", return_value=self.policy["reviewer"]), \
                patch.object(c.board, "inspect_query", return_value=dict(items=rows)):
            with self.assertRaisesRegex(c.ConfigurationError, "22: subscription mismatch"):
                c.run(self.policy["query"], self.policy["reviewer"])
            c.command.assert_not_called()
            c.live_cluster.deploy.assert_not_called()

    def test_invalid_connection_tenant_blocks_before_deployment(self):
        with patch.dict(os.environ, self.env, clear=True):
            with self.assertRaisesRegex(c.ConfigurationError, "service connection"):
                c.run(self.policy["query"], self.policy["reviewer"])
            c.live_cluster.deploy.assert_not_called()

    def run_query(self):
        c.command.side_effect = lambda args, *a, **kw: (
            self.plan["tenant"] + "\n" if args[:3] == ["az", "account", "show"] else "[]")
        rows = [dict(item=17, status="candidate"), dict(item=22, status="skip")]
        with patch.dict(os.environ, self.env, clear=True), patch.object(c.shutil, "which", return_value="tool"), \
                patch.object(c.board, "verify_reviewer", return_value=self.policy["reviewer"]), \
                patch.object(c.board, "inspect_query", return_value=dict(items=rows)) as inspect:
            c.run(self.policy["query"], self.policy["reviewer"])
            inspect.assert_called_once_with(self.policy["query"], self.policy["reviewer"])

    def test_query_dispatches_only_eligible_families(self):
        self.run_query()
        self.assertFalse(any("storage" in call.args[0] for call in c.command.call_args_list))
        self.assertEqual([call.args[2] for call in c.live_plan.select.call_args_list], ["Esv5", "Esv6"])
        self.assertEqual(c.live_plan.select.call_args.args[3]["tenant"], self.plan["tenant"])
        self.assertEqual(len(self.calls), 2 * 3 * 2 * 7)
