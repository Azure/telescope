"""Exercise the generated CL2 runner without an Azure or Kubernetes connection."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
SCENARIO = ROOT / "kcl/ccp_team/hyperscale_apiserver_executing_seats"
FAKE_TOOLS = """#!/usr/bin/env python3
import datetime
import fcntl
import json
import os
from pathlib import Path
import sys

command = Path(sys.argv[0]).name
args = sys.argv[1:]
output = ""
status = 0
with open(os.environ["CL2_TEST_STATE"], "r+") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    state = json.load(stream)
    if command == "date":
        if "-d" in args:
            timestamp = args[args.index("-d") + 1]
            output = str(int(datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()))
        else:
            output = str(state["clock"])
    elif command == "sleep":
        state["clock"] += int(args[0])
    elif command == "kubectl":
        if args[0] == "create" and "--dry-run=client" in args:
            if args[1] == "namespace":
                output = "namespace manifest"
            else:
                path = args[args.index("-f") + 1]
                namespace = "kperf-secrets" if "kperf" in path else "clusterloader2"
                output = ("kperf-secrets " if "kperf" in path else "cl2 ") + namespace
        elif args[0] == "apply":
            path = args[args.index("-f") + 1]
            if path == "-":
                sys.stdin.read()
            else:
                namespace = "kperf-secrets" if "kperf" in path else "clusterloader2"
                state["events"].append(["apply", namespace, state["clock"]])
                if namespace == "kperf-secrets":
                    state["secondAttempted"] = True
                    if state.get("secondApplyFails"):
                        status = 1
        elif args[:2] == ["get", "job"]:
            namespace = next(a.split("=", 1)[1] for a in args if a.startswith("--namespace="))
            if any("status.startTime" in a for a in args):
                output = "1970-01-01T00:01:40Z"
            elif any("status.conditions" in a for a in args):
                condition = state["secondCondition" if namespace == "kperf-secrets" else "firstCondition"]
                if condition == "after-second":
                    condition = "Complete" if state.get("secondAttempted") else ""
                output = condition
                state["events"].append(["condition", namespace, condition])
            else:
                output = "status: {}"
        elif args[:2] != ["get", "pods"]:
            raise RuntimeError("Unexpected kubectl arguments: " + repr(args))
    else:
        raise RuntimeError("Unexpected tool: " + command)
    stream.seek(0)
    json.dump(state, stream)
    stream.truncate()
if output:
    print(output)
sys.exit(status)
"""


class TestStaggeredCl2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pipeline = yaml.safe_load((SCENARIO / "pipeline.yaml").read_text())

    def steps(self, tier):
        return next(stage for stage in self.pipeline["stages"] if stage["stage"] == tier)["jobs"][0]["steps"]

    def render_waves(self, tier="H8"):
        render = next(step for step in self.steps(tier) if step.get("displayName") == "Render CL2 manifest")
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            for name in ("cl2.yaml", "kperf-job.yaml"):
                shutil.copyfile(SCENARIO / name, workspace / name)
            subprocess.run(["bash"], input=render["bash"].replace("$(Build.BuildId)", "123"), text=True, cwd=directory, check=True)
            return [
                list(yaml.safe_load_all(path.read_text()))
                for path in sorted(workspace.glob("cl2-rendered.yaml"))
            ]

    def run_jobs(self, tier="H8", first="Complete", second="Complete", second_apply_fails=False):
        step = next(step for step in self.steps(tier) if step.get("displayName") == "Run cluster loader 2")
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            tools = workspace / "bin"
            tools.mkdir()
            source = tools / "fake"
            source.write_text(FAKE_TOOLS)
            source.chmod(0o755)
            for name in ("kubectl", "date", "sleep"):
                (tools / name).symlink_to(source)
            state_path = workspace / "state.json"
            state_path.write_text(json.dumps({
                "clock": 140,
                "events": [],
                "firstCondition": first,
                "secondCondition": second,
                "secondApplyFails": second_apply_fails,
            }))
            script = step["inputs"]["inlineScript"].replace("$(Pipeline.Workspace)", directory)
            result = subprocess.run(
                ["bash"],
                input=script,
                text=True,
                capture_output=True,
                timeout=20,
                env={
                    **os.environ,
                    "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                    "CL2_TEST_STATE": str(state_path),
                },
            )
            return result, json.loads(state_path.read_text())["events"]

    def test_kperf_runs_even_if_cl2_fails(self):
        for condition, expected_status in (("Complete", 0), ("Failed", 1)):
            with self.subTest(first=condition):
                result, events = self.run_jobs(first=condition)
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                launches = [event for event in events if event[0] == "apply"]
                self.assertEqual(launches, [
                    ["apply", "clusterloader2", 140],
                    ["apply", "kperf-secrets", 140],
                ])
                self.assertIn(["condition", "kperf-secrets", "Complete"], events)

    def test_kperf_failure_is_reported_after_cl2_succeeds(self):
        result, events = self.run_jobs(second="Failed")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(["condition", "clusterloader2", "Complete"], events)
        self.assertIn(["condition", "kperf-secrets", "Failed"], events)

    def test_kperf_failure_still_waits_for_cl2(self):
        result, events = self.run_jobs(first="after-second", second="Failed")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        second_launch = next(i for i, event in enumerate(events) if event[:2] == ["apply", "kperf-secrets"])
        first_completion = events.index(["condition", "clusterloader2", "Complete"])
        self.assertGreater(first_completion, second_launch)

    def test_single_wave_preserves_its_result_without_launching_another_job(self):
        for condition, expected_status in (("Complete", 0), ("Failed", 1)):
            with self.subTest(first=condition):
                result, events = self.run_jobs(tier="H2", first=condition)
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                self.assertEqual([event for event in events if event[0] == "apply"], [
                    ["apply", "clusterloader2", 140],
                ])

    def test_rendered_waves_are_isolated_and_fit_provisioned_pod_capacity(self):
        create_kwok = next(step for step in self.steps("H8") if step.get("displayName") == "Create KWOK Nodes")["inputs"]["inlineScript"]
        kwok_nodes = int(re.search(r"--node-count\s+(\d+)", create_kwok).group(1))
        pod_slots = int(re.search(r"--node-pods\s+(\d+)", create_kwok).group(1))
        nodes_per_controller = int(re.search(r"--nodes-per-controller\s+(\d+)", create_kwok).group(1))
        manifests = self.render_waves()
        scoped_names = []
        total_pods = 0
        driver_counts = []
        for documents in manifests:
            self.assertNotIn("__CL2_", yaml.safe_dump(documents))
            job = next(item for item in documents if item["kind"] == "Job")
            namespace = job["metadata"]["namespace"]
            driver_counts.append(job["spec"]["parallelism"])
            self.assertEqual(job["spec"]["completions"], job["spec"]["parallelism"])
            self.assertTrue(all(
                item["metadata"]["namespace"] == namespace
                for item in documents if "namespace" in item["metadata"]
            ))
            roles = {item["metadata"]["name"] for item in documents if item["kind"] == "ClusterRole"}
            binding = next(item for item in documents if item["kind"] == "ClusterRoleBinding")
            self.assertIn(binding["roleRef"]["name"], roles)
            self.assertEqual(binding["subjects"][0]["namespace"], namespace)
            scoped_names.append({(item["kind"], item["metadata"]["name"]) for item in documents if item["kind"].startswith("ClusterRole")})
            args = job["spec"]["template"]["spec"]["containers"][0]["args"]
            workload_nodes = int(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--nodes=")))
            self.assertEqual(workload_nodes, 18000)
            if namespace == "clusterloader2":
                self.assertEqual(job["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"], {"cpu": "12", "memory": "96Gi"})
                self.assertFalse(any(arg.startswith("--enable-exec-service=") for arg in args))
                overrides = next(item for item in documents if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "cl2-override")
                values = yaml.safe_load(overrides["data"]["override.yaml"])
                self.assertEqual(values["CL2_LOAD_TEST_THROUGHPUT"], 300)
                self.assertTrue(values["CL2_RATE_LIMIT_POD_CREATION"])
                pods_per_namespace = 100 * values["PODS_PER_NODE"]
                load_pods = (workload_nodes // 100) * (2 * (pods_per_namespace // 4 - 1) + pods_per_namespace // 2 - 1)
                self.assertEqual(load_pods, 503460)
                self.assertEqual(workload_nodes * values["PODS_PER_NODE"] / values["CL2_LOAD_TEST_THROUGHPUT"], 28 * 60)
                total_pods += job["spec"]["parallelism"] * (load_pods + workload_nodes + kwok_nodes)
        self.assertEqual(driver_counts, [8])
        self.assertLess(total_pods, kwok_nodes * pod_slots)
        runner_pool = next(step for step in self.steps("H8") if step.get("displayName") == "Create node pool cl2pool")["inputs"]["inlineScript"]
        runner_nodes = int(re.search(r"--node-count\s+(\d+)", runner_pool).group(1))
        self.assertEqual(runner_nodes, 8)
        self.assertIn('--node-vm-size "Standard_D32d_v4"', runner_pool)
        controller_pool = next(step for step in self.steps("H8") if step.get("displayName") == "Create node pool kwokpool")["inputs"]["inlineScript"]
        controller_nodes = int(re.search(r"--node-count\s+(\d+)", controller_pool).group(1))
        controllers = (kwok_nodes + nodes_per_controller - 1) // nodes_per_controller
        self.assertGreaterEqual(controller_nodes * 3, controllers)

    def test_kperf_creates_secrets_for_sixty_minutes_without_retries(self):
        config = yaml.safe_load((SCENARIO / "kperf-secrets.yaml").read_text())["specs"][0]
        self.assertEqual(config["rate"], 3000)
        self.assertEqual(config["duration"], 3600)
        self.assertEqual(config["total"], 0)
        self.assertEqual(config["maxRetries"], 0)
        self.assertEqual(len(config["requests"]), 1)
        request = config["requests"][0]["postDel"]
        self.assertEqual(request["resource"], "secrets")
        self.assertEqual(request["payloadSize"], 128)
        self.assertEqual(request["deleteRatio"], 0)
        script = next(step for step in self.steps("H8") if step.get("displayName") == "Run cluster loader 2")["inputs"]["inlineScript"]
        self.assertIn("/kperf-rendered.yaml", script)
        self.assertNotIn("clusterloader2-second", script)
        job = yaml.safe_load((SCENARIO / "kperf-job.yaml").read_text())
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], config["duration"] + 300)
        pod = job["spec"]["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "kperf-secrets")
        self.assertEqual(pod["nodeSelector"], {"agentpool": "kperfpool"})
        self.assertEqual(pod["tolerations"], [{"key": "kperf", "operator": "Exists", "effect": "NoSchedule"}])
        pool = next(step for step in self.steps("H8") if step.get("displayName") == "Create node pool kperfpool")["inputs"]["inlineScript"]
        self.assertRegex(pool, r"--node-count\s+1\b")
        self.assertIn('--node-vm-size "Standard_D8ds_v4"', pool)
        self.assertEqual(pod["containers"][0]["resources"]["requests"], {"cpu": "6", "memory": "24Gi"})
        self.assertIn("--node-taints kperf=true:NoSchedule", pool)
        self.assertEqual(pod["restartPolicy"], "Never")
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        command = pod["containers"][0]["args"][0]
        self.assertIn('--kubeconfig=""', command)
        self.assertIn("--max-retries 0", command)
        rbac = list(yaml.safe_load_all((SCENARIO / "kperf-rbac.yaml").read_text()))
        role = next(item for item in rbac if item["kind"] == "Role")
        self.assertEqual(role["metadata"]["namespace"], request["namespace"])
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["secrets"], "verbs": ["create"]}])
        binding = next(item for item in rbac if item["kind"] == "RoleBinding")
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": pod["serviceAccountName"], "namespace": request["namespace"]}])
        flow = next(item for item in rbac if item["kind"] == "FlowSchema")
        self.assertEqual(flow["spec"]["priorityLevelConfiguration"], {"name": "global-default"})
        self.assertEqual(flow["spec"]["matchingPrecedence"], 100)
        self.assertEqual(flow["spec"]["rules"], [{
            "subjects": [{
                "kind": "ServiceAccount",
                "serviceAccount": {"name": pod["serviceAccountName"], "namespace": request["namespace"]},
            }],
            "resourceRules": [{
                "verbs": ["create"],
                "apiGroups": [""],
                "resources": ["secrets"],
                "namespaces": [request["namespace"]],
                "clusterScope": False,
            }],
        }])
        setup = next(step for step in self.steps("H8") if step.get("displayName") == "Prepare kperf Secret service account and configuration")["inputs"]["inlineScript"]
        self.assertLess(setup.index("kubectl get prioritylevelconfiguration global-default"), setup.index("kubectl apply"))

    def test_failed_kperf_submission_still_waits_for_cl2(self):
        result, events = self.run_jobs(first="after-second", second_apply_fails=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(["condition", "clusterloader2", "Complete"], events)

    def test_other_tiers_keep_single_deployment_wave(self):
        for tier in ("H2", "H4"):
            with self.subTest(tier=tier):
                self.assertFalse(any("kperf" in step.get("displayName", "").lower() for step in self.steps(tier)))
                manifests = self.render_waves(tier)
                self.assertEqual(len(manifests), 1)
                job = next(item for item in manifests[0] if item["kind"] == "Job")
                self.assertEqual(job["spec"]["template"]["spec"]["containers"][0]["resources"]["requests"]["cpu"], "6")
                configmap = next(item for item in manifests[0] if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "cl2-testconfig")
                self.assertIn("deployment.yaml", configmap["data"])
                self.assertNotIn("secret.yaml", configmap["data"])
                overrides = next(item for item in manifests[0] if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "cl2-override")
                self.assertEqual(yaml.safe_load(overrides["data"]["override.yaml"])["CL2_LOAD_TEST_THROUGHPUT"], 750)


if __name__ == "__main__":
    unittest.main()
