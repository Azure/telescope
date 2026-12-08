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
                namespace = "clusterloader2-second" if "second" in path else "clusterloader2"
                output = "cl2 " + namespace
        elif args[0] == "apply":
            path = args[args.index("-f") + 1]
            if path == "-":
                sys.stdin.read()
            else:
                namespace = "clusterloader2-second" if "second" in path else "clusterloader2"
                state["events"].append(["apply", namespace, state["clock"]])
                if namespace == "clusterloader2-second":
                    state["secondAttempted"] = True
                    if state.get("secondApplyFails"):
                        status = 1
        elif args[:2] == ["get", "job"]:
            namespace = next(a.split("=", 1)[1] for a in args if a.startswith("--namespace="))
            if any("status.startTime" in a for a in args):
                output = "1970-01-01T00:01:40Z"
            elif any("status.conditions" in a for a in args):
                condition = state["secondCondition" if namespace.endswith("-second") else "firstCondition"]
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
            for name in ("cl2.yaml", "cl2-secrets.yaml"):
                shutil.copyfile(SCENARIO / name, workspace / name)
            subprocess.run(["bash"], input=render["bash"], text=True, cwd=directory, check=True)
            return [
                list(yaml.safe_load_all(path.read_text()))
                for path in sorted(workspace.glob("*-rendered.yaml"))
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

    def test_second_wave_launches_thirty_minutes_after_start_for_either_first_outcome(self):
        for condition, expected_status in (("Complete", 0), ("Failed", 1)):
            with self.subTest(first=condition):
                result, events = self.run_jobs(first=condition)
                self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                launches = [event for event in events if event[0] == "apply"]
                self.assertEqual(launches, [
                    ["apply", "clusterloader2", 140],
                    ["apply", "clusterloader2-second", 1900],
                ])
                self.assertIn(["condition", "clusterloader2-second", "Complete"], events)

    def test_second_wave_failure_is_reported_after_first_wave_succeeds(self):
        result, events = self.run_jobs(second="Failed")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(["condition", "clusterloader2", "Complete"], events)
        self.assertIn(["condition", "clusterloader2-second", "Failed"], events)

    def test_failed_second_launch_still_waits_for_first_wave(self):
        result, events = self.run_jobs(first="after-second", second_apply_fails=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        second_launch = next(i for i, event in enumerate(events) if event[:2] == ["apply", "clusterloader2-second"])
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
                self.assertEqual(job["spec"]["backoffLimitPerIndex"], 0)
                self.assertEqual(job["spec"]["template"]["spec"]["restartPolicy"], "Never")
                self.assertFalse(any(arg.startswith("--enable-exec-service=") for arg in args))
                overrides = next(item for item in documents if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "cl2-override")
                values = yaml.safe_load(overrides["data"]["override.yaml"])
                self.assertEqual(values["CL2_LOAD_TEST_THROUGHPUT"], 400)
                self.assertTrue(values["CL2_RATE_LIMIT_POD_CREATION"])
                pods_per_namespace = 100 * values["PODS_PER_NODE"]
                load_pods = (workload_nodes // 100) * (2 * (pods_per_namespace // 4 - 1) + pods_per_namespace // 2 - 1)
                self.assertEqual(load_pods, 449460)
                self.assertEqual(workload_nodes * values["PODS_PER_NODE"] / values["CL2_LOAD_TEST_THROUGHPUT"], 18 * 60 + 45)
                total_pods += job["spec"]["parallelism"] * (load_pods + workload_nodes + kwok_nodes)
        self.assertEqual(driver_counts, [8, 4])
        self.assertTrue(scoped_names[0].isdisjoint(scoped_names[1]))
        self.assertLess(total_pods, kwok_nodes * pod_slots)
        runner_pool = next(step for step in self.steps("H8") if step.get("displayName") == "Create node pool cl2pool")["inputs"]["inlineScript"]
        runner_nodes = int(re.search(r"--node-count\s+(\d+)", runner_pool).group(1))
        self.assertGreaterEqual(runner_nodes, sum(driver_counts))
        controller_pool = next(step for step in self.steps("H8") if step.get("displayName") == "Create node pool kwokpool")["inputs"]["inlineScript"]
        controller_nodes = int(re.search(r"--node-count\s+(\d+)", controller_pool).group(1))
        controllers = (kwok_nodes + nodes_per_controller - 1) // nodes_per_controller
        self.assertGreaterEqual(controller_nodes * 3, controllers)

    def test_second_wave_runs_only_secret_creation_with_twenty_four_minute_nominal_schedule(self):
        documents = self.render_waves()[1]
        job = next(item for item in documents if item["kind"] == "Job")
        self.assertEqual(job["metadata"]["namespace"], "clusterloader2-second")
        self.assertEqual(job["spec"]["completionMode"], "Indexed")
        self.assertEqual(job["spec"]["backoffLimitPerIndex"], 10)
        self.assertNotIn("backoffLimit", job["spec"])
        self.assertNotIn("maxFailedIndexes", job["spec"])
        pod = job["spec"]["template"]["spec"]
        self.assertEqual(pod["restartPolicy"], "Never")
        container = pod["containers"][0]
        self.assertEqual(
            [arg for arg in container["args"] if arg.startswith("--enable-exec-service=")],
            ["--enable-exec-service=false"],
        )
        config_path = next(arg.split("=", 1)[1] for arg in container["args"] if arg.startswith("--testconfig="))
        self.assertFalse(any(arg.startswith("--testoverrides=") for arg in container["args"]))
        mounts = {
            mount["mountPath"]: mount
            for mount in container["volumeMounts"]
        }
        config_mount = mounts["/root/perf-tests/clusterloader2/" + config_path]
        volume = next(item for item in pod["volumes"] if item["name"] == config_mount["name"])
        configmap = next(item for item in documents if item["kind"] == "ConfigMap" and item["metadata"]["name"] == volume["configMap"]["name"])
        config = yaml.safe_load(configmap["data"][config_mount["subPath"]])
        self.assertFalse(config["namespace"]["deleteStaleNamespaces"])
        self.assertFalse(config["namespace"]["deleteAutomanagedNamespaces"])
        self.assertEqual(len(config["steps"]), 1)
        step = config["steps"][0]
        self.assertNotIn("module", step)
        self.assertNotIn("measurements", step)
        self.assertEqual(len(step["phases"]), 1)
        phase = step["phases"][0]
        self.assertEqual(phase["namespaceRange"], {"min": 1, "max": config["namespace"]["number"]})
        self.assertEqual(len(phase["objectBundle"]), 1)
        template_path = phase["objectBundle"][0]["objectTemplatePath"]
        template_mount = mounts[str(Path(config_mount["mountPath"]).parent / template_path)]
        self.assertEqual(template_mount["name"], volume["name"])
        template = configmap["data"][template_mount["subPath"]]
        secret = yaml.safe_load(template.replace("{{.Name}}", "secret-0"))
        self.assertEqual(secret["kind"], "Secret")
        self.assertEqual(secret["type"], "Opaque")
        self.assertEqual(sum(len(value.encode("ascii")) for value in secret["stringData"].values()), 128)
        self.assertEqual(set(configmap["data"]), {config_mount["subPath"], template_mount["subPath"]})
        tuning = next(item for item in config["tuningSets"] if item["name"] == phase["tuningSet"])
        qps = tuning["globalQPSLoad"]["qps"]
        secret_count = config["namespace"]["number"] * phase["replicasPerNamespace"]
        self.assertEqual(qps, 750)
        self.assertEqual(tuning["globalQPSLoad"]["burst"], 100)
        self.assertEqual(secret_count, 1080000)
        self.assertEqual(secret_count / qps, 24 * 60)
        self.assertEqual(secret_count * job["spec"]["parallelism"], 4320000)

    def test_other_tiers_keep_single_deployment_wave(self):
        for tier in ("H2", "H4"):
            with self.subTest(tier=tier):
                manifests = self.render_waves(tier)
                self.assertEqual(len(manifests), 1)
                configmap = next(item for item in manifests[0] if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "cl2-testconfig")
                self.assertIn("deployment.yaml", configmap["data"])
                self.assertNotIn("secret.yaml", configmap["data"])
                overrides = next(item for item in manifests[0] if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "cl2-override")
                self.assertEqual(yaml.safe_load(overrides["data"]["override.yaml"])["CL2_LOAD_TEST_THROUGHPUT"], 750)


if __name__ == "__main__":
    unittest.main()
