import copy
import json
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import audit
import board
import evidence
import qualification
import quota
import runner
import sku


def ident(n):
    return str(UUID(int=n))


REQUEST = {
    "subscription": board.ONBOARDING_SUBSCRIPTION,
    "regions": ["westus3", "eastus2"],
    "dependencyDueDate": "2030-03-01",
    "skuFamilies": ["Dav7", "Dadsv7", "Dalv7", "Daldv7"],
    "maxAvailableQuota": 5000,
}


def item(number=17):
    return {
        "id": number, "rev": 1,
        "fields": {
            "System.TeamProject": "CloudNativeCompute",
            "System.WorkItemType": "Feature",
            "System.State": "Active",
            "System.Title": "VM onboarding",
            "System.Tags": "Other;AKSVMOnboarding",
            "System.AssignedTo": {"id": ident(2)},
            "System.CreatedBy": {"id": ident(3)},
            "System.Description": "AKS-SKU-TEST " + json.dumps(REQUEST),
        },
    }


def arm():
    return {"status": "pass", "clean": True, "proof": "receipt",
            "nodes": [1, 50, 0], "pods": [1, 50], "seconds": [1, None, 2, 3, 4]}


BASELINE = {"item": 17, "family": "Dav7", "subscription": ident(1), "region": "westus3",
            "target": "Standard_D2a_v7", "system": "Standard_D4s_v5",
            "control": "Standard_D2s_v5", "generation": 1, "settings": {"count": 50}}


def pair(n):
    return {"id": ident(n), "baseline": copy.deepcopy(BASELINE),
            "arms": {"target": arm(), "control": arm()}}


class IntakeTests(unittest.TestCase):
    def test_extracts_ordered_regions_and_families(self):
        data, status = board.parse_test_block("<p>AKS-SKU-TEST</p><pre>" + json.dumps(REQUEST) + "</pre>")
        self.assertEqual(status, "candidate")
        self.assertEqual(data, REQUEST)

    def test_single_region_normalizes(self):
        request = dict(REQUEST)
        request.pop("regions")
        request["region"] = "westus3"
        data, _ = board.parse_test_block("AKS-SKU-TEST " + json.dumps(request))
        self.assertEqual(data["regions"], ["westus3"])

    def test_duplicate_markers_and_duplicate_json_keys_block(self):
        with self.assertRaises(ValueError):
            board.parse_test_block("AKS-SKU-TEST {} AKS-SKU-TEST {}")
        text = json.dumps(REQUEST).replace('"maxAvailableQuota": 5000', '"maxAvailableQuota": 5000, "maxAvailableQuota": 1')
        with self.assertRaises(ValueError):
            board.parse_test_block("AKS-SKU-TEST " + text)

    def test_malformed_requests_block(self):
        for field, value in (("subscription", "bad"), ("maxAvailableQuota", True),
                             ("regions", []), ("regions", ["West US"]),
                             ("skuFamilies", ["Dav7", "dav7"]), ("dependencyDueDate", "2030-02-31")):
            data = dict(REQUEST, **{field: value})
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                board.parse_test_block("AKS-SKU-TEST " + json.dumps(data))
        with self.assertRaises(ValueError):
            board.parse_test_block("AKS-SKU-TEST " + json.dumps(dict(REQUEST, securityProfile={})))

    def test_window_is_inclusive_start_and_exclusive_end(self):
        data = dict(REQUEST, scheduledWindow={"start": "2030-03-01T01:00:00Z", "end": "2030-03-01T02:00:00Z"})
        text = "AKS-SKU-TEST " + json.dumps(data)
        for hour, minute, expected in ((0, 59, "defer"), (1, 0, "candidate"), (2, 0, "expired")):
            _, status = board.parse_test_block(text, datetime(2030, 3, 1, hour, minute, tzinfo=timezone.utc))
            self.assertEqual(status, expected)

    def test_scope_and_marker_hold(self):
        self.assertEqual(board.classify(item(), [], ident(2))["status"], "candidate")
        other = item()
        fields = other["fields"]
        fields["System.Description"] = fields["System.Description"].replace(
            board.ONBOARDING_SUBSCRIPTION, ident(1))
        self.assertEqual(board.classify(other, [], ident(2))["reason"], "SubscriptionMismatch")
        self.assertEqual(board.classify(item(), [{"text": "aks-sku-result:17:final"}], ident(2))["status"], "reconcile")
        with self.assertRaises(ValueError):
            board.classify(item(), [], ident(4))
        row = item()
        row["fields"]["System.Tags"] = "notAKSVMOnboarding"
        self.assertEqual(board.classify(row, [], ident(2))["status"], "skip")

    def test_only_trusted_scoped_daily_marker_permits_reintake(self):
        comment = {"text": "<p>aks-sku-daily:17:run:123</p>", "createdBy": {"id": ident(2)}}
        self.assertEqual(board.classify(item(), [comment], ident(2))["status"], "candidate")
        for change in (
            {"createdBy": {"id": ident(3)}},
            {"createdBy": None},
            {"modifiedBy": {"id": ident(3)}},
            {"text": "aks-sku-daily:18:run:123"},
            {"text": "aks-sku-daily:17:run:123 aks-sku-result:17:final"},
            {"text": "aks-sku-daily:17:run:0"},
        ):
            with self.subTest(change=change):
                self.assertEqual(board.classify(item(), [dict(comment, **change)], ident(2))["status"], "reconcile")

    def test_query_requires_complete_flat_response(self):
        with patch.object(board, "az_rest", return_value={"queryType": "flat", "workItems": [{"id": 17}, {"id": 17}]}):
            self.assertEqual(board.saved_query(ident(9)), [17])
        for response in ([], {"queryType": "flat"}, {"queryType": "tree", "workItems": []},
                         {"queryType": "flat", "workItems": [{"id": True}]}):
            with self.subTest(response=response), patch.object(board, "az_rest", return_value=response):
                with self.assertRaises(ValueError):
                    board.saved_query(ident(9))

    def test_comment_pagination_and_revision(self):
        comment1 = {"id": 1, "workItemId": 17, "text": "hello"}
        comment2 = {"id": 2, "workItemId": 17, "text": "world"}
        responses = [item(), {"totalCount": 2, "comments": [comment1], "continuationToken": "a&b"},
                     {"totalCount": 2, "comments": [comment2]}, item()]
        with patch.object(board, "az_rest", side_effect=responses) as rest:
            _, comments = board.item_snapshot(17)
        self.assertEqual(comments, [comment1, comment2])
        self.assertIn("continuationToken=a%26b", rest.call_args_list[2].args[0])

    def test_incomplete_or_changed_history_blocks(self):
        with patch.object(board, "az_rest", return_value=[]):
            with self.assertRaises(ValueError):
                board.item_snapshot(17)
        with patch.object(board, "az_rest", side_effect=[item(), {"totalCount": 1, "comments": []}]):
            with self.assertRaises(ValueError):
                board.item_snapshot(17)
        changed = item()
        changed["rev"] = 2
        with patch.object(board, "az_rest", side_effect=[item(), {"totalCount": 0, "comments": []}, changed]):
            with self.assertRaises(ValueError):
                board.item_snapshot(17)

    @patch("board.time.sleep")
    def test_boards_throttle_recovers(self, sleep):
        error = subprocess.CalledProcessError(1, "az", stderr="429 Too Many Requests\nRetry-After: 12")
        success = subprocess.CompletedProcess("az", 0, stdout='{"ok":true}')
        with patch.object(subprocess, "run", side_effect=[error, success]) as run:
            self.assertEqual(board.az_rest(board.ORG), {"ok": True})
        sleep.assert_called_once_with(12)
        self.assertEqual(run.call_count, 2)

    @patch("board.time.sleep")
    def test_boards_throttle_bounded(self, sleep):
        error = subprocess.CalledProcessError(1, "az", stderr="ERROR: Too Many Requests")
        with patch.object(subprocess, "run", side_effect=error) as run:
            with self.assertRaisesRegex(board.BoardsError, "429.*4 attempts"):
                board.verify_reviewer(ident(2))
        self.assertEqual(run.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10, 20])

    @patch("board.time.sleep")
    def test_boards_long_retry_after_does_not_retry_early(self, sleep):
        error = subprocess.CalledProcessError(1, "az", stderr="429 Retry-After: 120")
        with patch.object(subprocess, "run", side_effect=error):
            with self.assertRaisesRegex(board.BoardsError, "deadline"):
                board.verify_reviewer(ident(2))
        sleep.assert_not_called()

    def test_boards_error_hides_response(self):
        error = subprocess.CalledProcessError(1, "az", stderr="Forbidden: TF400813 private detail line 429")
        with patch.object(subprocess, "run", side_effect=error) as run:
            with self.assertRaisesRegex(board.BoardsError, "connectionData.*FORBIDDEN TF400813") as caught:
                board.verify_reviewer(ident(2))
            run.assert_called_once()
            self.assertNotIn("private detail", str(caught.exception))

    def test_pinned_reader_keeps_human_reviewer(self):
        with patch.dict(board.os.environ, AKS_VM_BOARDS_READER_ID=ident(3)), \
                patch.object(board, "az_rest", return_value={"authenticatedUser": {"id": ident(3)}}) as rest:
            self.assertEqual(board.verify_reviewer(ident(2)), ident(2))
            rest.return_value = {"authenticatedUser": {"id": ident(2)}}
            with self.assertRaises(board.BoardsError):
                board.verify_reviewer(ident(2))

    @patch.dict(board.os.environ, AKS_VM_BOARDS_READER_ID="$(AKS_VM_BOARDS_READER_ID)")
    def test_authenticated_reviewer_mismatch_blocks(self):
        with patch.object(board, "az_rest", return_value={"authenticatedUser": {"id": ident(3)}}):
            with self.assertRaises(ValueError):
                board.verify_reviewer(ident(2))

    @patch.dict(board.os.environ, AKS_VM_BOARDS_READER_ID="")
    def test_manual_preview_is_scoped_and_omits_private_fields(self):
        row = item()
        row["fields"]["System.Tags"] = "AKS-VM-SKU-TEST"
        self.assertEqual(board.classify(row, [], ident(2))["status"], "skip")
        with patch.object(board, "verify_reviewer", return_value=ident(2)), \
                patch.object(board, "saved_query", return_value=[17]), \
                patch.object(board, "item_snapshot", return_value=(row, [])) as read:
            with self.assertRaises(board.BoardsError):
                board.manual_preview(ident(9), ident(2), 18)
            read.assert_not_called()
            result = board.manual_preview(ident(9), ident(2), 17)
            self.assertEqual(result["request"], REQUEST)
            self.assertEqual(result["reviewer"], ident(2))
            self.assertEqual(result["query"], ident(9))
            row["fields"]["System.State"] = "Closed"
            with self.assertRaises(board.BoardsError):
                board.manual_preview(ident(9), ident(2), 17)

    def test_discovery_does_not_read_work_item_contents(self):
        with patch.object(board, "verify_reviewer", return_value=ident(2)), \
                patch.object(board, "saved_query", return_value=[17, 18]), \
                patch.object(board, "item_snapshot") as snapshot:
            result = board.discover(ident(9), ident(2))
        self.assertEqual(result["items"], [17, 18])
        snapshot.assert_not_called()

    def test_inspection_is_scoped_to_one_item(self):
        with patch.object(board, "verify_reviewer", return_value=ident(2)), \
                patch.object(board, "item_snapshot", return_value=(item(), [])) as snapshot:
            result = board.inspect_item(17, ident(2))
        self.assertEqual(result, {"item": 17, "status": "candidate", "due": "2030-03-01"})
        snapshot.assert_called_once_with(17)

    def test_query_inspects_each_item_and_isolates_blockers(self):
        second = item(18)
        second["fields"]["System.Description"] = "AKS-SKU-TEST " + json.dumps(
            dict(REQUEST, dependencyDueDate="2029-01-01")
        )
        with patch.object(board, "verify_reviewer", return_value=ident(2)), \
                patch.object(board, "saved_query", return_value=[17, 18, 19]), \
                patch.object(board, "item_snapshot", side_effect=[(item(), []), (second, []),
                                                                    ValueError("private content")]):
            result = board.inspect_query(ident(9), ident(2))
        self.assertEqual([row["item"] for row in result["items"]], [18, 17, 19])
        self.assertEqual(result["items"][-1], {"item": 19, "status": "blocked", "reason": "ValueError"})
        self.assertNotIn("private content", json.dumps(result))
        self.assertEqual(result["liveExecution"], "disabled")


class SkuTests(unittest.TestCase):
    def test_exact_families_preserve_series(self):
        catalog = [{"name": name} for name in
                   ["Standard_D2a_v7", "Standard_D4a_v7", "Standard_D2as_v7", "Standard_D2ads_v7"]]
        self.assertEqual([x["name"] for x in sku.derive_target_candidates("Dav7", catalog)],
                         ["Standard_D2a_v7", "Standard_D4a_v7"])
        self.assertEqual([x["name"] for x in sku.derive_target_candidates("Dadsv7", catalog)],
                         ["Standard_D2ads_v7"])

    def test_only_documented_compatibility_rules(self):
        catalog = [{"name": name} for name in ["Standard_E2as_v7", "Standard_E4as_v7",
                                                "Standard_F2ads_v7", "Standard_F4ads_v7"]]
        self.assertEqual(len(sku.derive_target_candidates("Eav7", catalog)), 2)
        self.assertEqual([x["name"] for x in sku.derive_target_candidates("fadv7", catalog)],
                         ["Standard_F2ads_v7"])

    def test_no_live_or_speculative_planning(self):
        with self.assertRaises(RuntimeError):
            sku.plan_leg({})
        with self.assertRaises(RuntimeError):
            runner.execute({}, {}, False)
        self.assertEqual(runner.execute({}, {}, True)["qualifyingRounds"], 0)

    def test_cli_execute_is_disabled_before_network_or_mutation(self):
        cli = Path(__file__).resolve().parents[1] / "scripts" / "cli.py"
        for extra in ([], ["--dry-run"]):
            result = subprocess.run(
                [sys.executable, "-B", str(cli), "execute", "--entry", "{}", *extra],
                capture_output=True, text=True, timeout=5,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("disabled", result.stderr)


class PairDeadlineTests(unittest.TestCase):
    def test_both_arms_share_four_hour_monotonic_budget(self):
        clock = iter([100.0, 100.0, 3700.0, 14500.0])
        deadline = runner.PairDeadline(clock=lambda: next(clock))
        self.assertEqual(deadline.remaining(), 14400)
        self.assertEqual(deadline.remaining(), 10800)
        with self.assertRaises(runner.PairTimeout):
            deadline.remaining()

    def test_timeout_of_mutation_is_uncertain_not_retryable(self):
        deadline = runner.PairDeadline(clock=lambda: 0.0)
        with patch.object(runner.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("az", 14400)) as run:
            with self.assertRaises(runner.UncertainMutation):
                deadline.run(["az", "aks", "create"], mutation=True)
            run.assert_called_once()
        with patch.object(runner.subprocess, "run",
                          side_effect=subprocess.TimeoutExpired("az", 14400)):
            with self.assertRaises(runner.PairTimeout):
                deadline.run(["az", "aks", "show"], mutation=False)

    def test_expired_budget_does_not_launch_and_bad_input_fails(self):
        clock = iter([10.0, 14410.0])
        deadline = runner.PairDeadline(clock=lambda: next(clock))
        with patch.object(runner.subprocess, "run") as run:
            with self.assertRaises(runner.PairTimeout):
                deadline.run(["az"], mutation=True)
            run.assert_not_called()
        deadline = runner.PairDeadline(clock=lambda: 0.0)
        for args, mutation in (([], True), ("az", True), (["az", ""], True), (["az"], None)):
            with self.subTest(args=args, mutation=mutation), self.assertRaises(ValueError):
                deadline.run(args, mutation=mutation)


class QuotaTests(unittest.TestCase):
    def test_shared_family_buckets_and_total(self):
        target = {"vcpus": 2, "quotaFamily": "D"}
        system = {"vcpus": 4, "quotaFamily": "D"}
        control = {"vcpus": 2, "quotaFamily": "D"}
        result = quota.evaluate(target, system, control, 100, {"D": {"used": 10, "limit": 300},
                                                               "cores": {"used": 20, "limit": 300}})
        self.assertTrue(result["fits"])
        self.assertEqual(result["readings"]["D"]["additional"], 224)
        self.assertEqual(result["readings"]["cores"]["additional"], 224)

    def test_missing_quota_and_control_mismatch_block(self):
        target = {"vcpus": 2, "quotaFamily": "D"}
        system = {"vcpus": 4, "quotaFamily": "E"}
        with self.assertRaises(ValueError):
            quota.evaluate(target, system, None, 100, {})
        with self.assertRaises(ValueError):
            quota.evaluate(target, system, {"vcpus": 4, "quotaFamily": "D"}, 100, {})


class AuditTests(unittest.TestCase):
    def test_only_exact_absence_proofs_in_scope_are_accepted(self):
        groups = ["sku-probe-1", "sku-probe-1-nodes"]
        rows = []
        for group in groups:
            for timestamp in ("2030-01-01T00:00:00Z", "2030-01-01T00:00:15Z"):
                rows.append({"subscription": ident(1), "group": group, "exists": False,
                             "showError": "ResourceGroupNotFound", "showErrorGroup": group,
                             "time": timestamp})
        self.assertEqual(audit.check_absence(ident(1), groups, rows)["kind"],
                         "offline-audit-structure-unverified")
        for index, key, value in ((0, "showError", "Forbidden"), (0, "exists", None),
                                  (0, "subscription", ident(2)),
                                  (1, "time", "2030-01-01T00:00:14Z")):
            changed = copy.deepcopy(rows)
            changed[index][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                audit.check_absence(ident(1), groups, changed)
        with self.assertRaises(ValueError):
            audit.check_absence(ident(1), groups, rows[:-1])


class QualificationTests(unittest.TestCase):
    def test_three_pairs_and_censored_timing(self):
        report = qualification.replay(17, BASELINE, [pair(20), pair(21), pair(22)])
        self.assertEqual(report["action"], "complete")
        self.assertEqual(report["qualifyingReceipts"], 3)
        self.assertEqual(report["table"][1]["target"]["censored"], 3)
        self.assertIsNone(report["table"][1]["target"]["meanSeconds"])
        with self.assertRaises(ValueError):
            qualification.replay(17, BASELINE, [pair(20), pair(21), pair(22), pair(23)])

    def test_failed_or_unclean_attempts_never_count(self):
        entry = pair(20)
        entry["arms"]["target"]["clean"] = False
        report = qualification.replay(17, BASELINE, [entry])
        self.assertEqual((report["action"], report["qualifyingReceipts"]), ("stop-unverified", 0))
        entry["arms"]["target"] = arm()
        entry["arms"]["target"]["pods"] = [1, 1]
        with self.assertRaises(ValueError):
            qualification.replay(17, BASELINE, [entry])

    def test_control_rotation_and_baseline_mismatch(self):
        entry = pair(20)
        entry["arms"]["control"] = {"status": "pure-capacity", "clean": True}
        self.assertEqual(qualification.replay(17, BASELINE, [entry])["action"], "rotate-control")
        entry["baseline"]["region"] = "eastus2"
        with self.assertRaises(ValueError):
            qualification.replay(17, BASELINE, [entry])

    def test_three_attempt_daily_limit_stops_after_exclusions(self):
        attempts = [pair(20)]
        for n in range(21, 23):
            entry = pair(n)
            entry["arms"]["target"] = {"status": "conflict", "clean": True}
            attempts.append(entry)
        report = qualification.replay(17, BASELINE, attempts)
        self.assertEqual((report["action"], report["qualifyingReceipts"], report["excluded"]),
                         ("stop-daily-limit", 1, 2))
        with self.assertRaises(ValueError):
            qualification.replay(17, BASELINE, attempts + [pair(23)])


class EvidenceTests(unittest.TestCase):
    def fixture(self, count):
        vmss = f"/subscriptions/{ident(1)}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachineScaleSets/vmss"
        digest = "sha256:" + "a" * 64
        scope = {"count": count, "size": "Standard_D2a_v7", "arch": "x64", "run": ident(5),
                 "peer": "peer-node", "vmss": vmss, "image_digest": digest}
        nodes, pods, logs = [], [], {}
        for i in range(count):
            pod_uid = ident(1000 + i)
            node_name = f"node-{i}"
            nodes.append({
                "metadata": {"name": node_name, "uid": ident(2000 + i), "labels": {
                    "kubernetes.azure.com/agentpool": "probe", "node.kubernetes.io/instance-type": scope["size"]}},
                "spec": {"providerID": f"azure://{vmss}/virtualMachines/{i}"},
                "status": {"conditions": [{"type": "Ready", "status": "True"}],
                           "nodeInfo": {"architecture": "amd64", "bootID": ident(3000 + i)}}})
            pods.append({"metadata": {"uid": pod_uid, "labels": {"run": scope["run"], "role": "probe"}},
                         "spec": {"nodeName": node_name, "containers": [{"name": "probe", "image": "example/probe@" + digest}]},
                         "status": {"conditions": [{"type": "Ready", "status": "True"}],
                                    "containerStatuses": [{"name": "probe", "imageID": "example/probe@" + digest, "ready": True}]}})
            logs[pod_uid] = [{"node": node_name, "ok": True, "dns": True, "https": True,
                              "peer": scope["peer"], "cpu": 333328333350000, "ram": 4194304}]
        scope["single"] = pods[0]["metadata"]["uid"]
        return scope, nodes, pods, logs

    def test_fifty_distinct_probes_pass_offline(self):
        scope, nodes, pods, logs = self.fixture(50)
        self.assertEqual(len(evidence.verify_pod_phase(scope, nodes, pods, logs)), 50)

    def test_missing_pod_duplicate_uid_or_wrong_probe_blocks(self):
        scope, nodes, pods, logs = self.fixture(50)
        with self.assertRaises(ValueError):
            evidence.verify_pod_phase(scope, nodes, pods[:-1], logs)
        pods[1]["metadata"]["uid"] = pods[0]["metadata"]["uid"]
        with self.assertRaises(ValueError):
            evidence.verify_pod_phase(scope, nodes, pods, logs)
        scope, nodes, pods, logs = self.fixture(1)
        logs[pods[0]["metadata"]["uid"]][-1]["dns"] = False
        with self.assertRaises(ValueError):
            evidence.verify_pod_phase(scope, nodes, pods, logs)

    def test_replacement_and_wrong_image_block(self):
        scope, nodes, pods, logs = self.fixture(50)
        scope["single"] = ident(99)
        with self.assertRaises(ValueError):
            evidence.verify_pod_phase(scope, nodes, pods, logs)
        scope, nodes, pods, logs = self.fixture(1)
        pods[0]["status"]["containerStatuses"][0]["imageID"] = "wrong"
        with self.assertRaises(ValueError):
            evidence.verify_pod_phase(scope, nodes, pods, logs)

    def test_peer_must_be_only_ready_endpoint_on_system_pool(self):
        conditions = [{"type": "Ready", "status": "True"}]
        node = {"metadata": {"name": "system-node", "labels": {"kubernetes.azure.com/agentpool": "system"}},
                "status": {"conditions": conditions}}
        pod = {"metadata": {"uid": ident(31)}, "spec": {"nodeName": "system-node"},
               "status": {"conditions": conditions, "podIP": "10.0.0.1"}}
        service = {"spec": {"clusterIP": "10.0.0.2"}}
        endpoints = {"subsets": [{"addresses": [{"ip": "10.0.0.1", "targetRef": {"uid": ident(31)}}]}]}
        self.assertEqual(evidence.verify_peer(node, pod, service, endpoints), "system-node")
        endpoints["subsets"][0]["addresses"].append({"ip": "10.0.0.3"})
        with self.assertRaises(ValueError):
            evidence.verify_peer(node, pod, service, endpoints)


class SyntheticWorkflowTests(unittest.TestCase):
    def test_discovery_inspection_quota_and_replay_remain_offline(self):
        with patch.object(board, "az_rest", side_effect=[
                {"authenticatedUser": {"id": ident(2)}},
                {"queryType": "flat", "workItems": [{"id": 17}]},
                {"authenticatedUser": {"id": ident(2)}},
                item(), {"totalCount": 0, "comments": []}, item()]):
            self.assertEqual(board.discover(ident(9), ident(2))["items"], [17])
            self.assertEqual(board.inspect_item(17, ident(2))["status"], "candidate")
        result = quota.evaluate({"vcpus": 2, "quotaFamily": "D"},
                                {"vcpus": 4, "quotaFamily": "D"},
                                {"vcpus": 2, "quotaFamily": "D"}, 100,
                                {"D": {"used": 0, "limit": 500}, "cores": {"used": 0, "limit": 500}})
        self.assertEqual(result["kind"], "offline-arithmetic-unverified")
        report = qualification.replay(17, BASELINE, [pair(20), pair(21), pair(22)])
        self.assertEqual(report["kind"], "offline-replay-unverified")
        self.assertEqual(report["action"], "complete")


if __name__ == "__main__":
    unittest.main()
