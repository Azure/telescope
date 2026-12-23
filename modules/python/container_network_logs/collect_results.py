"""Convert ClusterLoader2 reports from the container network logs scale test into result records.

Writes one JSON line per measurement data item, with the same fields as the v1 network-scale
results (modules/python/clusterloader2/network-scale/scale.py on main). The run ID and run URL
are not in the record, because the pipeline adds them in the result envelope.
"""
import argparse
import json
import os
from datetime import datetime, timezone
from xml.etree import ElementTree

import yaml

from utils.logger_config import get_logger, setup_logging

logger = get_logger(__name__)

# v1 accepts both separators after "GenericPrometheusQuery" (modules/python/clusterloader2/utils.py on main).
PROMETHEUS_QUERY_PREFIXES = ("GenericPrometheusQuery ", "GenericPrometheusQuery_")
# Report types the config produces. Other files in the report directory are skipped.
REPORT_PREFIXES = (
    "PodStartupLatency_",
    "StatefulPodStartupLatency_",
    "StatelessPodStartupLatency_",
    "APIResponsivenessPrometheus_",
    *PROMETHEUS_QUERY_PREFIXES,
)
# Measurement name of the run-level record written when CL2 stops before it writes junit.xml.
RUN_FAILURE_MEASUREMENT = "ClusterLoader2Run"


def measurement_and_group(file_name):
    """Return (measurement, group) for a CL2 report file name, or None for other files.

    CL2 names reports "<measurement>_<group>_<timestamp>.json". For GenericPrometheusQuery,
    <measurement> is "GenericPrometheusQuery <query name>" or "GenericPrometheusQuery_<query name>",
    and the query name is used, as in v1.
    """
    if not file_name.startswith(REPORT_PREFIXES):
        return None
    measurement, group, _ = file_name.rsplit("_", 2)
    for prefix in PROMETHEUS_QUERY_PREFIXES:
        measurement = measurement.removeprefix(prefix)
    return measurement, group


def junit_status(junit_file):
    """Return the test status and the failure message of the first test case."""
    suites = list(ElementTree.parse(junit_file).getroot().iter("testsuite"))
    if not suites:
        raise ValueError(f"no testsuite in {junit_file}")
    status = "success" if int(suites[0].get("failures")) == 0 else "failure"
    first_case = suites[0].find("testcase")
    failure = first_case.find("failure") if first_case is not None else None
    return status, failure.text if failure is not None else None


def cloud_info(cluster):
    return {
        "cloud": "azure",
        "region": cluster["location"],
        "fqdn": cluster["fqdn"],
        "k8s_version": cluster["currentKubernetesVersion"],
        "sku_tier": cluster["sku"]["tier"],
        "subscription": cluster["id"].split("/")[2],
        "network_profile": cluster["networkProfile"],
        "agentpool_profile": cluster["agentPoolProfiles"],
    }


def build_records(report_dir, overrides, cluster, start_timestamp, observability_tool, trigger_reason, now,
                  failure_reason=None):
    """Return the result records for a run.

    If junit.xml is missing, for example because CL2 was OOM-killed, the records get status
    "failure" and one extra run-level record holds failure_reason, so the failed run is still stored.
    """
    junit_file = os.path.join(report_dir, "junit.xml")
    junit_missing = not os.path.isfile(junit_file)
    if junit_missing:
        status = "failure"
        failure = f"junit.xml not found. {failure_reason or 'No termination reason available.'}"
        logger.warning("FAILED BENCHMARK: %s", failure)
    else:
        status, failure = junit_status(junit_file)
    namespaces = overrides["CL2_FORTIO_NAMESPACES"]
    deployments_per_namespace = overrides["CL2_FORTIO_DEPLOYMENTS_PER_NAMESPACE"]
    servers_per_deployment = overrides["CL2_FORTIO_SERVERS_PER_DEPLOYMENT"]
    clients_per_deployment = overrides["CL2_FORTIO_CLIENTS_PER_DEPLOYMENT"]
    queries_per_second = overrides["CL2_FORTIO_CLIENT_QUERIES_PER_SECOND"]
    template = {
        "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": status,
        "observability_tool": observability_tool,
        "test_details": {
            "trigger_reason": trigger_reason,
            "observability_tool": observability_tool,
            "repository": "",
            "repository_ref": "",
            "traffic_generator": "fortio",
            "traffic_namespaces": namespaces,
            "traffic_deployments_per_namespace": deployments_per_namespace,
            "traffic_servers_per_deployment": servers_per_deployment,
            "traffic_clients_per_deployment": clients_per_deployment,
            "traffic_pods": namespaces * deployments_per_namespace * (servers_per_deployment + clients_per_deployment),
            "network_policies": overrides["CL2_NETWORK_POLICIES_PER_NAMESPACE"],
            "generate_container_network_logs": overrides["CL2_GENERATE_CONTAINER_NETWORK_LOGS"],
            "label_traffic_pods": False,
            "requests_per_second": queries_per_second,
            "details": failure,
        },
        "cloud_info": cloud_info(cluster),
        "test_type": "default-config",
        "start_timestamp": start_timestamp,
        "fortio_servers_per_deployment": servers_per_deployment,
        "fortio_clients_per_deployment": clients_per_deployment,
        "fortio_client_queries_per_second": queries_per_second,
        "fortio_client_connections": overrides["CL2_FORTIO_CLIENT_CONNECTIONS"],
        "fortio_namespaces": namespaces,
        "fortio_deployments_per_namespace": deployments_per_namespace,
    }

    records = []
    for file_name in sorted(os.listdir(report_dir)):
        names = measurement_and_group(file_name)
        if names is None:
            continue
        with open(os.path.join(report_dir, file_name), encoding="utf-8") as report:
            data = json.load(report)
        # Queries with no samples, such as the Retina ones on an ACNS cluster, have "dataItems": null.
        items = (data["dataItems"] or []) if "dataItems" in data else [data]
        if not items:
            logger.warning("No data items in %s", file_name)
        measurement, group = names
        records.extend({**template, "group": group, "measurement": measurement, "result": item} for item in items)
    if junit_missing:
        records.append({**template, "group": "scale-test", "measurement": RUN_FAILURE_MEASUREMENT, "result": None})
    return records


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", required=True, help="Directory with the CL2 reports and junit.xml")
    parser.add_argument("--overrides-file", required=True, help="CL2 overrides file used for the run")
    parser.add_argument("--cluster-info-file", required=True, help="Output of 'az aks show --output json'")
    parser.add_argument("--start-timestamp", required=True, help="Benchmark start time, recorded in each result")
    parser.add_argument("--observability-tool", required=True, help="Observability tool under test, e.g. acns")
    parser.add_argument("--trigger-reason", required=True, help="Why the run started, e.g. Schedule or Manual")
    parser.add_argument("--records-file", required=True, help="Output file, one JSON record per line")
    parser.add_argument("--failure-reason", default="",
                        help="Job and container termination reason, recorded if junit.xml is missing")
    return parser.parse_args(argv)


def main(argv=None):
    setup_logging()
    args = parse_args(argv)
    with open(args.overrides_file, encoding="utf-8") as overrides_file:
        overrides = yaml.safe_load(overrides_file)
    with open(args.cluster_info_file, encoding="utf-8") as cluster_file:
        cluster = json.load(cluster_file)
    records = build_records(
        args.report_dir,
        overrides,
        cluster,
        args.start_timestamp,
        args.observability_tool,
        args.trigger_reason,
        datetime.now(timezone.utc),
        args.failure_reason,
    )
    if not records:
        raise SystemExit(f"FAILED RESULT COLLECTION: no measurement records in {args.report_dir}")
    with open(args.records_file, "w", encoding="utf-8") as records_file:
        for record in records:
            records_file.write(json.dumps(record) + "\n")
    logger.info("Wrote %d records to %s", len(records), args.records_file)


if __name__ == "__main__":
    main()
