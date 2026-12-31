import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import paired


def uid(number):
    return str(UUID(int=number))


BASELINE = {
    "item": 17, "family": "Dav7", "subscription": uid(1), "region": "westus3",
    "target": "Standard_D2a_v7", "system": "Standard_D4s_v5",
    "control": "Standard_D2s_v5", "generation": 1, "settings": {"count": 50},
}
DIGEST = "sha256:" + "a" * 64
READY = [{"type": "Ready", "status": "True"}]


def attempts(count=1):
    return [
        {"id": f"pair-{i}", "baseline": copy.deepcopy(BASELINE), "arms": {
            role: {"run": uid(10 + 2 * i + index), "size": BASELINE[role],
                   "arch": "x64", "image_digest": DIGEST}
            for index, role in enumerate(paired.ROLES)}}
        for i in range(count)
    ]


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def namespace(arm):
    return uid(UUID(arm["run"]).int + 100)


def pool(arm, count):
    return {"id": "/subscriptions/sub/pools/probe", "run": arm["run"],
            "size": arm["size"], "mode": "User", "autoscaling": False,
            "disk": "Managed", "os": "Ubuntu", "count": count}


def peer_snapshot():
    return {
        "peer_node": {"metadata": {"name": "peer", "labels": {
            "kubernetes.azure.com/agentpool": "system"}}, "status": {"conditions": READY}},
        "peer_pod": {"metadata": {"uid": uid(99)}, "spec": {"nodeName": "peer"},
                     "status": {"conditions": READY, "podIP": "10.1.0.1"}},
        "service": {"spec": {"clusterIP": "10.1.0.2"}},
        "endpoints": {"subsets": [{"addresses": [{"ip": "10.1.0.1",
                                                   "targetRef": {"uid": uid(99)}}]}]},
        "deployment": {"metadata": {"generation": 1}, "spec": {"replicas": 1},
                       "status": {"observedGeneration": 1, "readyReplicas": 1}},
    }


def phase_snapshot(phase, arm, start, end):
    if phase == "prepare":
        return dict(peer_snapshot(), pool=pool(arm, 0), nodes=[], pods=[],
                    namespace_absent_before=True, namespace_uid=namespace(arm))
    count = {"scale_1": 1, "pod_1": 1, "scale_50": 50, "pod_50": 50, "scale_0": 0}[phase]
    vmss = ("/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/"
            "virtualMachineScaleSets/vmss")
    nodes, pods, logs, timing = [], [], {}, {}
    for i in range(count):
        name, pod_uid = f"node-{i}", uid(1000 + i)
        nodes.append({"metadata": {"name": name, "uid": uid(2000 + i), "labels": {
            "kubernetes.azure.com/agentpool": "probe", "node.kubernetes.io/instance-type": arm["size"]}},
            "spec": {"providerID": f"azure://{vmss}/virtualMachines/{i}"},
            "status": {"conditions": READY, "nodeInfo": {"architecture": "amd64", "bootID": uid(3000 + i)}}})
        pods.append({"metadata": {"uid": pod_uid, "labels": {"run": arm["run"], "role": "probe"}},
                     "spec": {"nodeName": name, "containers": [{"name": "probe", "image": "probe@" + DIGEST}]},
                     "status": {"conditions": READY, "containerStatuses": [
                         {"name": "probe", "imageID": "probe@" + DIGEST, "ready": True}]}})
        logs[pod_uid] = [{"node": name, "ok": True, "dns": True, "https": True,
                          "peer": "peer", "cpu": 333328333350000, "ram": 4194304}]
        if phase == "pod_1" or (phase == "pod_50" and i != 0):
            timing[pod_uid] = {"first_seen": start, "first_ready": end, "ready_on_first": False}
    return {"pool": pool(arm, count), "nodes": nodes, "pods": pods, "logs": logs,
            "arm_succeeded": True, "arm_succeeded_at": end, "nodes_observed_at": end,
            "timing": timing, "vmsses": [{"id": vmss, "run": arm["run"], "size": arm["size"],
                                            "pool": "probe", "disk": "Managed", "image": "ubuntu"}]}


class Driver:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.mutate = None
        self.pending = None
        self.cleanup_bad = set()
        self.reconcile_bad = set()
        self.unknown_error = None
        self.prepared = set()

    def start_pair(self, phase, attempt, remaining):
        self.calls.append(("start", phase, tuple(attempt["arms"]), self.clock.now, remaining))
        return phase, attempt, self.clock.now

    def poll_pair(self, handle):
        phase, attempt, start = handle
        if self.pending == phase:
            return None
        if self.unknown_error == phase:
            raise RuntimeError("unexpected driver bug")
        self.clock.now += 1
        result = {}
        for role, arm in attempt["arms"].items():
            if phase == "preflight":
                snapshot = {"baseline": copy.deepcopy(BASELINE), "idle": True,
                            "only_system_pool": True, "namespace_absent": True,
                            "probe_vmsses": [], "combined_quota_fit": True}
            else:
                snapshot = phase_snapshot(phase, arm, start, self.clock.now)
            result[role] = {"outcome": "ok", "evidence": snapshot}
        if phase == "prepare":
            self.prepared.update(arm["run"] for arm in attempt["arms"].values())
        if self.mutate:
            self.mutate(phase, result)
        return result

    def cancel_pair(self, handle):
        self.calls.append(("cancel", handle[0], self.clock.now))

    def reconcile(self, arm):
        self.calls.append(("reconcile", arm["run"], self.clock.now))
        return {"run": arm["run"], "terminal": arm["run"] not in self.reconcile_bad,
                "owned": True, "no_active_operations": True}

    def cleanup(self, arm):
        self.calls.append(("cleanup", arm["run"], self.clock.now))
        return {"run": arm["run"], "namespace_uid": namespace(arm) if arm["run"] in self.prepared else None,
                "namespace_absent": arm["run"] not in self.cleanup_bad, "pool_absent": True,
                "probe_vmsses": [], "credentials_absent": True, "only_system_pool": True,
                "system_count": 1, "system_healthy": True}


class PairedTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.driver = Driver(self.clock)

    def run_simulation(self, count=1, **kwargs):
        return paired.simulate(BASELINE, attempts(count), self.driver, clock=self.clock,
                               sleep=self.clock.sleep, **kwargs)

    def test_three_pairs_phases_both_arms_cooldown_and_no_live_receipt(self):
        result = self.run_simulation(3)
        self.assertEqual(result["status"], "simulated-complete")
        self.assertEqual(result["kind"], "simulation-only-non-qualifying")
        starts = [call for call in self.driver.calls if call[0] == "start"]
        phases = ["preflight", "prepare", *paired.PHASES]
        self.assertEqual([x[1] for x in starts], phases * 3)
        self.assertTrue(all(call[2] == ("target", "control") for call in starts))
        self.assertGreaterEqual(starts[7][3] - starts[6][3], 120)
        self.assertGreaterEqual(starts[14][3] - starts[13][3], 120)
        for pair in result["attempts"]:
            for arm in pair["arms"].values():
                self.assertEqual(list(arm["phases"].values()), ["simulated-verified"] * 5)
                self.assertEqual(arm["seconds"], [1, 1, 1, 1, 1])
                self.assertEqual(arm["cleanup"]["status"], "simulated-verified")

    def test_censored_timing_and_new_pods_only(self):
        def mutate(phase, result):
            if phase == "pod_50":
                result["target"]["evidence"]["timing"][uid(1001)]["ready_on_first"] = True
        self.driver.mutate = mutate
        result = self.run_simulation()
        self.assertIsNone(result["attempts"][0]["arms"]["target"]["seconds"][3])
        self.assertEqual(result["attempts"][0]["arms"]["control"]["seconds"][3], 1)

    def test_rejects_bad_50_node_pod_and_log_proofs(self):
        def wrong_node(s):
            s["nodes"].pop()
        def wrong_pod(s):
            s["pods"].pop()
        def missing_log(s):
            s["logs"][uid(1001)][0]["https"] = False
        def duplicate_uid(s):
            s["pods"][1]["metadata"]["uid"] = uid(1000)
        def wrong_vmss(s):
            s["vmsses"][0]["size"] = "wrong"
        def missing_single(s):
            s["pods"][0]["metadata"]["uid"] = uid(9999)
        def extra_pod(s):
            s["pods"].append(copy.deepcopy(s["pods"][0]))
        for phase, change in (("scale_50", wrong_node), ("pod_50", wrong_pod),
                              ("pod_50", missing_log), ("pod_50", duplicate_uid),
                              ("pod_50", wrong_vmss), ("pod_50", missing_single),
                              ("pod_50", extra_pod)):
            with self.subTest(phase=phase, change=change.__name__):
                self.setUp()
                self.driver.mutate = lambda p, r: change(r["target"]["evidence"]) if p == phase else None
                result = self.run_simulation(2)
                self.assertEqual(len(result["attempts"]), 1)
                self.assertEqual(result["attempts"][0]["arms"]["target"]["phases"][phase], "evidence-rejected")
                self.assertEqual(result["attempts"][0]["arms"]["control"]["phases"][phase], "simulated-verified")
                self.assertEqual(result["attempts"][0]["arms"]["target"]["cleanup"]["status"], "simulated-verified")

    def test_failed_or_uncertain_arm_freezes_pair_without_retry(self):
        for outcome in ("failed", "uncertain"):
            with self.subTest(outcome=outcome):
                self.setUp()
                def mutate(phase, result):
                    if phase == "scale_1":
                        result["control"] = {"outcome": outcome, "error": "mutation outcome"}
                self.driver.mutate = mutate
                result = self.run_simulation(3)
                self.assertEqual(len(result["attempts"]), 1)
                self.assertEqual(result["attempts"][0]["arms"]["control"]["phases"]["scale_1"], outcome)
                self.assertNotIn("pod_1", [c[1] for c in self.driver.calls if c[0] == "start"])
                self.assertEqual(len([c for c in self.driver.calls if c[0] == "reconcile"]), 2)

    def test_phase_deadline_cancels_then_reconciles_and_cleans(self):
        self.driver.pending = "scale_1"
        result = self.run_simulation(2)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(self.clock.now, 2402)
        self.assertEqual(result["attempts"][0]["arms"]["target"]["phases"]["scale_1"], "timeout")
        events = [c[0] for c in self.driver.calls]
        self.assertLess(events.index("cancel"), events.index("reconcile"))
        self.assertEqual(events.count("cleanup"), 2)
        self.assertEqual(len(result["attempts"]), 1)

    def test_pair_deadline_is_shared_across_phases(self):
        original = paired._dispatch
        def delayed_start(driver, phase, *args):
            if phase == "scale_50":
                self.clock.now = paired.PAIR_LIMIT - 1
            return original(driver, phase, *args)
        with patch.object(paired, "_dispatch", side_effect=delayed_start):
            result = self.run_simulation()
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(self.clock.now, paired.PAIR_LIMIT)
        self.assertEqual(result["attempts"][0]["arms"]["target"]["phases"]["scale_50"],
                         "completed-unverified")

    def test_partial_completion_is_preserved_when_other_arm_times_out(self):
        original = self.driver.poll_pair
        first = True
        def partial_poll(handle):
            nonlocal first
            if handle[0] != "scale_1":
                return original(handle)
            if first:
                first = False
                return {"target": original(handle)["target"]}
            return None
        with patch.object(self.driver, "poll_pair", side_effect=partial_poll):
            result = self.run_simulation()
        arms = result["attempts"][0]["arms"]
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(arms["target"]["phases"]["scale_1"], "completed-unverified")
        self.assertEqual(arms["control"]["phases"]["scale_1"], "timeout")
        self.assertIn("evidence", arms["target"]["observations"]["scale_1"])

    def test_partial_uncertain_result_cancels_other_arm_and_freezes(self):
        original = self.driver.poll_pair
        def partial_poll(handle):
            if handle[0] == "scale_1":
                return {"target": {"outcome": "uncertain", "error": "lost response"}}
            return original(handle)
        with patch.object(self.driver, "poll_pair", side_effect=partial_poll):
            result = self.run_simulation(2)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["attempts"][0]["arms"]["target"]["phases"]["scale_1"], "uncertain")
        self.assertIn("cancel", [c[0] for c in self.driver.calls])

    def test_rejects_bad_single_peer_and_zero_proofs(self):
        def wrong_dns(s):
            s["logs"][uid(1000)][0]["dns"] = False
        def wrong_peer(s):
            s["peer_node"]["metadata"]["labels"]["kubernetes.azure.com/agentpool"] = "probe"
        def leftover_pod(s):
            s["pods"] = [{}]
        def missing_arm_success(s):
            s["arm_succeeded"] = False
        for phase, change in (("pod_1", wrong_dns), ("prepare", wrong_peer),
                              ("scale_0", leftover_pod), ("scale_1", missing_arm_success)):
            with self.subTest(phase=phase):
                self.setUp()
                self.driver.mutate = lambda p, r: change(r["target"]["evidence"]) if p == phase else None
                result = self.run_simulation()
                self.assertNotEqual(result["status"], "simulated-complete")
                if phase != "prepare":
                    self.assertEqual(result["attempts"][0]["arms"]["target"]["phases"][phase],
                                     "evidence-rejected")

    def test_validation_deadline_is_enforced_even_on_final_phase(self):
        original = paired._check_phase
        def delayed(phase, *args):
            value = original(phase, *args)
            if phase == "scale_0":
                self.clock.now = paired.PAIR_LIMIT
            return value
        with patch.object(paired, "_check_phase", side_effect=delayed):
            result = self.run_simulation()
        self.assertEqual(result["status"], "timeout")
        self.assertNotEqual(result["attempts"][0]["status"], "simulated-complete")

    def test_cancel_during_pending_mutation_and_cleanup_outside_deadline(self):
        self.driver.pending = "scale_1"
        result = self.run_simulation(cancelled=lambda: self.clock.now >= 20)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["attempts"][0]["arms"]["control"]["phases"]["scale_1"], "cancelled")
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "cancel"]), 1)
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "cleanup"]), 2)

    def test_cancel_during_cooldown_does_not_start_next_pair(self):
        result = self.run_simulation(2, cancelled=lambda: self.clock.now >= 20)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "start"]), 7)
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "cleanup"]), 2)

    def test_timeout_cleanup_runs_after_the_pair_deadline(self):
        original = paired._dispatch
        def delayed(driver, phase, *args):
            if phase == "scale_50":
                self.clock.now = paired.PAIR_LIMIT - 1
            return original(driver, phase, *args)
        with patch.object(paired, "_dispatch", side_effect=delayed):
            result = self.run_simulation()
        self.assertEqual(result["status"], "timeout")
        cleanups = [call for call in self.driver.calls if call[0] == "cleanup"]
        self.assertEqual(len(cleanups), 2)
        self.assertTrue(all(call[2] >= paired.PAIR_LIMIT for call in cleanups))

    def test_read_phase_timeout_is_distinct_and_not_retried(self):
        self.driver.pending = "pod_1"
        result = self.run_simulation(3)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(self.clock.now, 1203)
        self.assertEqual(result["attempts"][0]["arms"]["target"]["phases"]["pod_1"], "timeout")
        self.assertEqual(len(result["attempts"]), 1)

    def test_unreconciled_arm_is_not_cleaned_and_both_are_checked(self):
        self.driver.reconcile_bad.add(attempts()[0]["arms"]["target"]["run"])
        result = self.run_simulation(2)
        self.assertEqual(result["status"], "cleanup-unverified")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "reconcile"]), 2)
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "cleanup"]), 1)

    def test_cleanup_absence_must_be_verified(self):
        self.driver.cleanup_bad.add(attempts()[0]["arms"]["control"]["run"])
        result = self.run_simulation(2)
        self.assertEqual(result["status"], "cleanup-unverified")
        self.assertEqual(result["attempts"][0]["arms"]["control"]["cleanup"]["status"], "unverified")
        self.assertEqual(len(result["attempts"]), 1)

    def test_unexpected_error_is_propagated_but_both_cleanups_run(self):
        self.driver.unknown_error = "scale_1"
        with self.assertRaisesRegex(RuntimeError, "unexpected driver bug"):
            self.run_simulation()
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "cleanup"]), 2)
        self.assertEqual(len([c for c in self.driver.calls if c[0] == "cancel"]), 1)

    def test_input_baseline_and_attempt_limits(self):
        cases = []
        changed = attempts()
        changed[0]["baseline"]["generation"] = 2
        cases.append(changed)
        changed = attempts()
        changed[0]["arms"]["control"]["size"] = "different"
        cases.append(changed)
        changed = attempts()
        changed[0]["arms"]["control"]["run"] = changed[0]["arms"]["target"]["run"]
        cases.append(changed)
        cases.append(attempts(4))
        cases.append([])
        for plan in cases:
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                paired.simulate(BASELINE, plan, self.driver, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(self.driver.calls, [])

    def test_preflight_mismatch_stops_before_prepare(self):
        def mutate(phase, result):
            if phase == "preflight":
                result["control"]["evidence"]["baseline"]["generation"] = 2
        self.driver.mutate = mutate
        result = self.run_simulation()
        self.assertEqual(result["status"], "evidence-rejected")
        self.assertEqual([c[1] for c in self.driver.calls if c[0] == "start"], ["preflight"])


if __name__ == "__main__":
    unittest.main()
