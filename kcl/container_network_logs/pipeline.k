import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure
import lib.steps.common
import lib.steps.k8s
import lib.util.asi_dashboard

# Container network logs (ACNS) scale test, migrated from the v1 pipeline
# "pipelines/perf-eval/CNI Benchmark/cnl-observability.yml" on main. The cluster, node pools
# and CL2 test config match v1 (scenarios/perf-eval/cnl-azurecni-overlay-cilium on main) so
# results stay comparable.

# Pipeline variable, set where the pipeline is registered so the subscription isn't in the
# repo. The default service connection needs Contributor and Azure Kubernetes Service RBAC
# Cluster Admin on it, because the cluster uses Azure RBAC for kubectl access.
SUBSCRIPTION_ID = "$(TELESCOPE_SUBSCRIPTION_ID)"
RESOURCE_GROUP = "$(RUN_ID)"
LOCATION = "canadacentral"
CLUSTER = "cnl-scale"
NAMESPACE = "clusterloader2"
CL2_CONFIG_DIR = "$(Pipeline.Workspace)/s/kcl/container_network_logs/cl2-config"
# Azure Pipelines empties Agent.TempDirectory after each job, so a reused agent has no old reports.
REPORT_DIR = "$(Agent.TempDirectory)/cl2-reports"
# Passed between steps: the collect step writes RECORDS_FILE, the format step turns it into
# RESULT_FILE, and UploadResult uploads RESULT_FILE.
RECORDS_FILE = "/tmp/cnl-records.jsonl"
RESULT_FILE = "/tmp/run-result.json"
SYSTEM_POOL_NODES = 5
# CL2 schedules its Prometheus server on the node labelled prometheus=true.
PROMETHEUS_POOL = azure.NodePool {
    name = "prompool"
    sku = "Standard_D32s_v5"
    count = 1
    labels = "prometheus=true"
}
# The fortio pods select scale-test=true (cl2-config/modules/fortio).
TRAFFIC_POOL = azure.NodePool {
    name = "traffic"
    sku = "Standard_D4s_v5"
    count = 1000
    maxPods = 250
    # v1 also set slo=true, but nothing reads it. NodePool quotes labels, so it takes only one.
    labels = "scale-test=true"
}
# Lifecycle tags on the per-run resource group and cluster. The shell evaluates the dates
# when the step runs. deletion_due_time is the v1 deletion delay (20 hours). A safety net
# for leaked resources; DeleteResourceGroup (always()) is the normal cleanup.
LIFECYCLE_TAGS = "owner=aks creation_time=$(date -u +%Y-%m-%dT%H:%M:%SZ) deletion_due_time=$(date -u -d '+20 hours' +%Y-%m-%dT%H:%M:%SZ)"

output = ap.Pipeline {
    name = "Container Network Logs Observability"
    # Scheduled and manual runs only: a run creates a 1006-node cluster, so it shouldn't run
    # on every push.
    trigger = "none"
    pr = "none"
    # Daily, the same cadence as v1 (definition 50). Azure DevOps cron times are UTC.
    schedules = [ap.Cron {
        cron = "0 3 * * *"
        displayName = "Daily 3AM UTC"
        branches = {include = ["v2"]}
        always = True
    }]
    pool = const.DEFAULT_POOL
    stages = [
        ap.Stage {
            stage = "acns"
            displayName = "Azure CNI Overlay with ACNS container network logs"
            jobs = [job.Job {
                job = "container_network_logs"
                displayName = "Container network logs scale test"
                # v1 value. A successful v1 run takes about 2 hours (build 86670).
                timeoutInMinutes = 720
                steps = [
                    common.SetRunId(),
                    common.InstallPythonDependencies(),
                    common.InstallKubeLogin(),
                    azure.Login(
                        SUBSCRIPTION_ID,
                        LOCATION),
                    azure.CreateResourceGroup(
                        RESOURCE_GROUP,
                        LOCATION,
                        SUBSCRIPTION_ID,
                        tags = LIFECYCLE_TAGS),
                    # Container network logs need the monitoring add-on (Container Insights).
                    azure.AzCli(
                        "Create AKS cluster",
                        """
az aks create \\
  --name "${CLUSTER}" \\
  --resource-group "${RESOURCE_GROUP}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --location "${LOCATION}" \\
  --tier standard \\
  --no-ssh-key \\
  --enable-aad \\
  --enable-azure-rbac \\
  --disable-local-accounts \\
  --network-plugin azure \\
  --network-plugin-mode overlay \\
  --network-dataplane cilium \\
  --pod-cidr 100.64.0.0/10 \\
  --enable-acns \\
  --enable-container-network-logs \\
  --enable-high-log-scale-mode \\
  --enable-addons monitoring \\
  --load-balancer-managed-outbound-ip-count 20 \\
  --max-pods 250 \\
  --nodepool-name default \\
  --node-count ${SYSTEM_POOL_NODES} \\
  --node-vm-size Standard_D4s_v5 \\
  --tags SkipAKSCluster=true ${LIFECYCLE_TAGS}
"""),
                    azure.CreateNodePool(
                        CLUSTER,
                        RESOURCE_GROUP,
                        SUBSCRIPTION_ID,
                        PROMETHEUS_POOL),
                    azure.CreateNodePool(
                        CLUSTER,
                        RESOURCE_GROUP,
                        SUBSCRIPTION_ID,
                        TRAFFIC_POOL),
                    azure.GetCredentials(
                        CLUSTER,
                        RESOURCE_GROUP,
                        SUBSCRIPTION_ID),
                    azure.AzCli(
                        "Convert kubeconfig to Entra ID login",
                        "kubelogin convert-kubeconfig -l azurecli"),
                    # v1 waited up to 60 minutes. Without a limit, a node that never becomes
                    # Ready would keep the 1006-node cluster until the job timeout.
                    azure.AzCli(
                        "Wait for all nodes to be Ready",
                        """
expected_nodes=${SYSTEM_POOL_NODES + PROMETHEUS_POOL.count + TRAFFIC_POOL.count}
while :; do
  ready_nodes=$(kubectl get nodes --output json \\
    | jq '[.items[] | select(any(.status.conditions[]; .type == "Ready" and .status == "True"))] | length')
  echo "Ready nodes: $ready_nodes / $expected_nodes"
  if [ "$ready_nodes" -ge "$expected_nodes" ]; then
    break
  fi
  sleep 30
done
""",
                        timeoutInMinutes = 60),
                    # ACNS installs the CRD after the cluster is created. The CL2 config creates
                    # a ContainerNetworkLog resource, so it fails without the CRD.
                    azure.AzCli(
                        "Wait for ContainerNetworkLog CRD",
                        """
deadline=$(( $(date +%s) + 300 ))
until kubectl get crd containernetworklogs.acn.azure.com; do
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "FAILED CLUSTER CHECK: ContainerNetworkLog CRD not installed after 300 seconds"
    exit 1
  fi
  sleep 10
done
"""),
                    common.RecordCurrentTime("BENCHMARK_START_TIME"),
                    azure.AzCli(
                        "Start ClusterLoader2",
                        """
kubectl create namespace "${NAMESPACE}"
tar -czf /tmp/cl2-config.tar.gz -C "${CL2_CONFIG_DIR}" .
kubectl create configmap cl2-config \\
  --namespace "${NAMESPACE}" \\
  --from-file=cl2-config.tar.gz=/tmp/cl2-config.tar.gz
kubectl apply -f "$(Pipeline.Workspace)/s/kcl/container_network_logs/manifests/cl2.yaml"
"""),
                    # Like v1, the results are uploaded even when the test fails, with status
                    # "failure". The last check step fails the job in that case.
                    # A v1 run takes about 80 minutes. The 6-hour wait leaves time for slow
                    # runs and still fits the 720-minute job with setup and cleanup.
                    k8s.WaitForK8sJobFinished(
                        NAMESPACE,
                        "cl2",
                        timeoutSeconds = 21600,
                        continueOnError = True),
                    common.RecordCurrentTime("BENCHMARK_END_TIME"),
                    # The cl2-results sidecar prints the report directory as a base64 tarball
                    # between two markers when the pod stops (manifests/cl2.yaml). If CL2 stops
                    # before it writes reports, for example when it is OOM-killed, the Job and
                    # container termination reason goes to the collector, which uploads a
                    # run-level failure record. The last check step then fails the job.
                    azure.AzCli(
                        "Collect ClusterLoader2 results",
                        """
mkdir -p "${REPORT_DIR}"
pod=$(kubectl get pods \\
  --namespace "${NAMESPACE}" \\
  --selector job-name=cl2 \\
  --output jsonpath='{.items[*].metadata.name}')
job_conditions=$(kubectl get job cl2 \\
  --namespace "${NAMESPACE}" \\
  --output json \\
  | jq -r '[.status.conditions[]? | select(.status == "True") | .type + " (" + (.reason // "no reason") + ")"] | join(", ")')
if [ -z "$job_conditions" ]; then
  job_conditions="none, the Job was still running"
fi
failure_reason="Job conditions: $job_conditions."
if [ -n "$pod" ]; then
  cl2_state=$(kubectl get pod "$pod" \\
    --namespace "${NAMESPACE}" \\
    --output json \\
    | jq -r '.status.containerStatuses[]? | select(.name == "cl2") | .state | to_entries[0] | .key + (if .value.reason then " " + .value.reason else "" end) + (if .value.exitCode != null then ", exit code " + (.value.exitCode | tostring) else "" end)')
  if [ -z "$cl2_state" ]; then
    cl2_state="not started"
  fi
  failure_reason="$failure_reason cl2 container: $cl2_state."
  if kubectl logs \\
      --namespace "${NAMESPACE}" \\
      "$pod" \\
      --container cl2-results > /tmp/cl2-results.log \\
    && grep -qx CL2_REPORTS_END /tmp/cl2-results.log; then
    sed -n '/^CL2_REPORTS_BEGIN$/,/^CL2_REPORTS_END$/{//!p}' /tmp/cl2-results.log \\
      | base64 -d \\
      | tar -xzf - -C "${REPORT_DIR}"
  else
    echo "##vso[task.logissue type=warning]The cl2-results container printed no reports. $failure_reason"
  fi
else
  failure_reason="$failure_reason No ClusterLoader2 pod found."
fi
ls -l "${REPORT_DIR}"

az aks show \\
  --name "${CLUSTER}" \\
  --resource-group "${RESOURCE_GROUP}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --output json > /tmp/aks-cluster.json

cd "$(Pipeline.Workspace)/s/modules/python"
export PYTHONPATH=$PYTHONPATH:$(pwd)
python3 container_network_logs/collect_results.py \\
  --report-dir "${REPORT_DIR}" \\
  --overrides-file "${CL2_CONFIG_DIR}/overrides.yaml" \\
  --cluster-info-file /tmp/aks-cluster.json \\
  --start-timestamp "$(BENCHMARK_START_TIME)" \\
  --observability-tool acns \\
  --trigger-reason "$(Build.Reason)" \\
  --records-file "${RECORDS_FILE}" \\
  --failure-reason "$failure_reason"
"""),
                    # One JSON line per measurement data item, in the envelope Telescope result
                    # storage expects. Printed to the log, then uploaded by the next step.
                    steps.Bash {
                        displayName = "Format results"
                        bash = """
set -exo pipefail
jq -c '{
  timestamp: .timestamp,
  run_id: "$(RUN_ID)",
  run_url: "$(System.TeamFoundationCollectionUri)$(System.TeamProject)/_build/results?buildId=$(Build.BuildId)",
  pipeline: "$(Build.DefinitionName)",
  result: .
}' "${RECORDS_FILE}" > "${RESULT_FILE}"
cat "${RESULT_FILE}"
"""
                    },
                    common.UploadResult(
                        const.DEFAULT_STORAGE_ACCOUNT,
                        const.DEFAULT_STORAGE_SUBSCRIPTION_ID,
                        const.DEFAULT_STORAGE_CONTAINER,
                        localFile = RESULT_FILE),
                    asi_dashboard.PrintAsiDashboardUrl(
                        CLUSTER,
                        RESOURCE_GROUP,
                        SUBSCRIPTION_ID,
                        "$(BENCHMARK_START_TIME)",
                        "$(BENCHMARK_END_TIME)"),
                    azure.AzCli(
                        "Check ClusterLoader2 result",
                        """
complete=$(kubectl get job cl2 \\
  --namespace "${NAMESPACE}" \\
  --output jsonpath='{.status.conditions[?(@.type=="Complete")].status}')
if [ "$complete" != "True" ]; then
  echo "FAILED BENCHMARK: ClusterLoader2 Job ${NAMESPACE}/cl2 did not complete successfully"
  exit 1
fi
# Catches a completed Job whose records still say "failure", for example without junit.xml.
if ! jq -se 'all(.status == "success")' "${RECORDS_FILE}" > /dev/null; then
  echo "FAILED BENCHMARK: some result records have status failure, see ${RECORDS_FILE}"
  exit 1
fi
"""),
                    azure.DeleteResourceGroup(
                        RESOURCE_GROUP,
                        SUBSCRIPTION_ID),
                ]
            }]
        },
    ]
}
