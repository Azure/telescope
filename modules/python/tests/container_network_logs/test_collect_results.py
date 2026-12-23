import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from container_network_logs import collect_results

OVERRIDES = {
    "CL2_FORTIO_NAMESPACES": 1,
    "CL2_FORTIO_DEPLOYMENTS_PER_NAMESPACE": 1000,
    "CL2_FORTIO_SERVERS_PER_DEPLOYMENT": 15,
    "CL2_FORTIO_CLIENTS_PER_DEPLOYMENT": 15,
    "CL2_FORTIO_CLIENT_QUERIES_PER_SECOND": 1500,
    "CL2_FORTIO_CLIENT_CONNECTIONS": 50,
    "CL2_NETWORK_POLICIES_PER_NAMESPACE": 1000,
    "CL2_GENERATE_CONTAINER_NETWORK_LOGS": True,
}

CLUSTER = {
    "id": "/subscriptions/00000000-0000-0000-0000-000000000001/resourcegroups/rg/providers/"
          "Microsoft.ContainerService/managedClusters/cnl",
    "location": "canadacentral",
    "fqdn": "cnl-dns.hcp.canadacentral.azmk8s.io",
    "currentKubernetesVersion": "1.33.5",
    "sku": {"tier": "Standard"},
    "networkProfile": {"networkPlugin": "azure", "networkDataplane": "cilium"},
    "agentPoolProfiles": [{"name": "default", "count": 5}],
}

PASSING_JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="ClusterLoaderV2" tests="2" failures="0" errors="0" time="300.000">
    <testcase name="scale-test overall" classname="ClusterLoaderV2" time="299.9"></testcase>
    <testcase name="scale-test: [step: 01] start measurements" classname="ClusterLoaderV2" time="0.1"></testcase>
</testsuite>
"""

FAILING_JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="ClusterLoaderV2" tests="2" failures="1" errors="0" time="300.000">
    <testcase name="scale-test overall" classname="ClusterLoaderV2" time="299.9">
        <failure type="Failure">pod startup latency too high</failure>
    </testcase>
    <testcase name="scale-test: [step: 01] start measurements" classname="ClusterLoaderV2" time="0.1"></testcase>
</testsuite>
"""

NOW = datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)


class MeasurementAndGroupTest(unittest.TestCase):
    def test_report_file_names(self):
        cases = {
            "PodStartupLatency_PodStartupLatency_scale-test_2026-12-01T04:00:00Z.json":
                ("PodStartupLatency_PodStartupLatency", "scale-test"),
            "StatefulPodStartupLatency_PodStartupLatency_scale-test_2026-12-01T04:00:00Z.json":
                ("StatefulPodStartupLatency_PodStartupLatency", "scale-test"),
            "StatelessPodStartupLatency_PodStartupLatency_scale-test_2026-12-01T04:00:00Z.json":
                ("StatelessPodStartupLatency_PodStartupLatency", "scale-test"),
            "APIResponsivenessPrometheus_scale-test_2026-12-01T04:00:00Z.json":
                ("APIResponsivenessPrometheus", "scale-test"),
            "GenericPrometheusQuery Cilium Average CPU Usage _scale-test_2026-12-01T04:00:00Z.json":
                ("Cilium Average CPU Usage ", "scale-test"),
            "GenericPrometheusQuery_CiliumAvgCPUUsage_scale-test_2026-12-01T04:00:00Z.json":
                ("CiliumAvgCPUUsage", "scale-test"),
            "junit.xml": None,
            "ResourceUsageSummary_scale-test_2026-12-01T04:00:00Z.json": None,
        }
        for file_name, expected in cases.items():
            with self.subTest(file_name=file_name):
                self.assertEqual(collect_results.measurement_and_group(file_name), expected)


class CollectResultsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(self.directory.cleanup)
        self.report_dir = os.path.join(self.directory.name, "reports")
        os.mkdir(self.report_dir)

    def write_report(self, file_name, content):
        with open(os.path.join(self.report_dir, file_name), "w", encoding="utf-8") as report:
            report.write(content if isinstance(content, str) else json.dumps(content))

    def write_inputs(self):
        overrides_file = os.path.join(self.directory.name, "overrides.yaml")
        with open(overrides_file, "w", encoding="utf-8") as file:
            file.write("".join(f"{key}: {json.dumps(value)}\n" for key, value in OVERRIDES.items()))
        cluster_file = os.path.join(self.directory.name, "cluster.json")
        with open(cluster_file, "w", encoding="utf-8") as file:
            json.dump(CLUSTER, file)
        return overrides_file, cluster_file

    def run_main(self):
        overrides_file, cluster_file = self.write_inputs()
        records_file = os.path.join(self.directory.name, "records.jsonl")
        collect_results.main([
            "--report-dir", self.report_dir,
            "--overrides-file", overrides_file,
            "--cluster-info-file", cluster_file,
            "--start-timestamp", "2026-12-01T03:00:00Z",
            "--observability-tool", "acns",
            "--trigger-reason", "Schedule",
            "--records-file", records_file,
        ])
        with open(records_file, encoding="utf-8") as file:
            return [json.loads(line) for line in file]

    def test_writes_one_record_per_data_item(self):
        self.write_report("junit.xml", PASSING_JUNIT)
        self.write_report(
            "GenericPrometheusQuery Cilium Average CPU Usage _scale-test_2026-12-01T04:00:00Z.json",
            {"version": "v1", "dataItems": [
                {"labels": {"Metric": "Perc99"}, "data": {"value": 0.5}},
                {"labels": {"Metric": "Perc50"}, "data": {"value": 0.1}},
            ]})
        self.write_report(
            "PodStartupLatency_PodStartupLatency_scale-test_2026-12-01T04:00:00Z.json",
            {"version": "1.0", "dataItems": [{"labels": {"Metric": "pod_startup"}, "data": {"Perc99": 2500}}]})
        # A measurement without data items contributes no records.
        self.write_report(
            "GenericPrometheusQuery Hubble Dropped Flows _scale-test_2026-12-01T04:00:00Z.json",
            {"version": "v1", "dataItems": []})
        self.write_report(
            "GenericPrometheusQuery Retina Max CPU Usage_scale-test_2026-12-01T04:00:00Z.json",
            {"version": "v1", "dataItems": None})
        self.write_report("ResourceUsageSummary_scale-test_2026-12-01T04:00:00Z.json", {"version": "v1"})

        records = self.run_main()

        self.assertEqual(
            [(r["measurement"], r["group"], r["result"]) for r in records],
            [
                ("Cilium Average CPU Usage ", "scale-test", {"labels": {"Metric": "Perc99"}, "data": {"value": 0.5}}),
                ("Cilium Average CPU Usage ", "scale-test", {"labels": {"Metric": "Perc50"}, "data": {"value": 0.1}}),
                ("PodStartupLatency_PodStartupLatency", "scale-test",
                 {"labels": {"Metric": "pod_startup"}, "data": {"Perc99": 2500}}),
            ])
        self.assertEqual(records[0], {
            "timestamp": records[0]["timestamp"],
            "status": "success",
            "group": "scale-test",
            "measurement": "Cilium Average CPU Usage ",
            "result": {"labels": {"Metric": "Perc99"}, "data": {"value": 0.5}},
            "observability_tool": "acns",
            "test_details": {
                "trigger_reason": "Schedule",
                "observability_tool": "acns",
                "repository": "",
                "repository_ref": "",
                "traffic_generator": "fortio",
                "traffic_namespaces": 1,
                "traffic_deployments_per_namespace": 1000,
                "traffic_servers_per_deployment": 15,
                "traffic_clients_per_deployment": 15,
                "traffic_pods": 30000,
                "network_policies": 1000,
                "generate_container_network_logs": True,
                "label_traffic_pods": False,
                "requests_per_second": 1500,
                "details": None,
            },
            "cloud_info": {
                "cloud": "azure",
                "region": "canadacentral",
                "fqdn": "cnl-dns.hcp.canadacentral.azmk8s.io",
                "k8s_version": "1.33.5",
                "sku_tier": "Standard",
                "subscription": "00000000-0000-0000-0000-000000000001",
                "network_profile": {"networkPlugin": "azure", "networkDataplane": "cilium"},
                "agentpool_profile": [{"name": "default", "count": 5}],
            },
            "test_type": "default-config",
            "start_timestamp": "2026-12-01T03:00:00Z",
            "fortio_servers_per_deployment": 15,
            "fortio_clients_per_deployment": 15,
            "fortio_client_queries_per_second": 1500,
            "fortio_client_connections": 50,
            "fortio_namespaces": 1,
            "fortio_deployments_per_namespace": 1000,
        })

    def test_failed_test_records_failure_status_and_message(self):
        self.write_report("junit.xml", FAILING_JUNIT)
        self.write_report(
            "APIResponsivenessPrometheus_scale-test_2026-12-01T04:00:00Z.json",
            {"version": "v1", "dataItems": [{"labels": {"Verb": "GET"}, "data": {"Perc99": 12.5}}]})

        records = collect_results.build_records(
            self.report_dir, OVERRIDES, CLUSTER, "2026-12-01T03:00:00Z", "acns", "Manual", NOW)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["timestamp"], "2026-12-01T04:30:00Z")
        self.assertEqual(records[0]["status"], "failure")
        self.assertEqual(records[0]["test_details"]["details"], "pod startup latency too high")
        self.assertEqual(records[0]["measurement"], "APIResponsivenessPrometheus")

    def test_early_failure_without_junit_writes_run_failure_record(self):
        # CL2 was OOM-killed before it wrote junit.xml or any report.
        overrides_file, cluster_file = self.write_inputs()
        records_file = os.path.join(self.directory.name, "records.jsonl")
        reason = "Job conditions: Failed (BackoffLimitExceeded). cl2 container: terminated OOMKilled, exit code 137."

        collect_results.main([
            "--report-dir", self.report_dir,
            "--overrides-file", overrides_file,
            "--cluster-info-file", cluster_file,
            "--start-timestamp", "2026-12-01T03:00:00Z",
            "--observability-tool", "acns",
            "--trigger-reason", "Schedule",
            "--records-file", records_file,
            "--failure-reason", reason,
        ])

        with open(records_file, encoding="utf-8") as file:
            records = [json.loads(line) for line in file]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failure")
        self.assertEqual(records[0]["measurement"], "ClusterLoader2Run")
        self.assertEqual(records[0]["group"], "scale-test")
        self.assertIsNone(records[0]["result"])
        self.assertEqual(records[0]["test_details"]["details"], f"junit.xml not found. {reason}")

    def test_fails_when_no_measurement_has_data(self):
        self.write_report("junit.xml", PASSING_JUNIT)
        self.write_report(
            "GenericPrometheusQuery Hubble Dropped Flows _scale-test_2026-12-01T04:00:00Z.json",
            {"version": "v1", "dataItems": []})

        with self.assertRaisesRegex(SystemExit, "FAILED RESULT COLLECTION: no measurement records"):
            self.run_main()


if __name__ == "__main__":
    unittest.main()
