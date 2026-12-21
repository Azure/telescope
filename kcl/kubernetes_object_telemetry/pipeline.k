import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure
import lib.steps.common

RESOURCE_GROUP = "$(RUN_ID)"
LOCATION = "australiaeast"
CLUSTER = "kubernetes-object-telemetry"
NAMESPACE = "otel-object-telemetry"

output = ap.Pipeline {
    name = "Kubernetes object telemetry"
    trigger = "none"
    pr = "none"
    pool = const.DEFAULT_POOL

    jobs = [
        job.Job {
            job = "kubernetes_object_telemetry"
            displayName = "Collect Kubernetes objects as logs"
            timeoutInMinutes = 90
            cancelTimeoutInMinutes = 15
            steps = [
                common.SetRunId(),
                steps.Task {
                    task = "KubeloginInstaller@0"
                    displayName = "Install kubelogin"
                    inputs.kubeloginVersion = "latest"
                },
                azure.Login(
                    const.DEFAULT_SUBSCRIPTION_ID,
                    LOCATION),
                azure.CreateResourceGroup(
                    RESOURCE_GROUP,
                    LOCATION,
                    const.DEFAULT_SUBSCRIPTION_ID),
                azure.AzCli(
                    "Create AKS cluster",
                    """
az aks create \\
  --name "${CLUSTER}" \\
  --resource-group "${RESOURCE_GROUP}" \\
  --subscription "${const.DEFAULT_SUBSCRIPTION_ID}" \\
  --location "${LOCATION}" \\
  --dns-name-prefix "$(RUN_ID)" \\
  --node-count 1 \\
  --node-vm-size Standard_D4ds_v5 \\
  --network-plugin azure \\
  --network-plugin-mode overlay \\
  --enable-managed-identity \\
  --enable-aad \\
  --enable-azure-rbac \\
  --disable-local-accounts \\
  --generate-ssh-keys \\
  --yes
"""),
                azure.GetCredentials(
                    CLUSTER,
                    RESOURCE_GROUP,
                    const.DEFAULT_SUBSCRIPTION_ID),
                azure.AzCli(
                    "Convert kubeconfig to Entra ID login",
                    "kubelogin convert-kubeconfig -l azurecli"),
                azure.AzCli(
                    "Deploy Collector",
                    """
kubectl apply -f "$(Build.SourcesDirectory)/kcl/kubernetes_object_telemetry/collector.yaml"
if ! kubectl --namespace "${NAMESPACE}" rollout status deployment/otel-collector --timeout=180s; then
  kubectl --namespace "${NAMESPACE}" describe pods -l app=otel-collector
  kubectl --namespace "${NAMESPACE}" logs deployment/otel-collector
  exit 1
fi

# Give the receiver time to establish its watches after the container starts.
sleep 30
"""),
                azure.AzCli(
                    "Deploy labeled probe Pod",
                    """
kubectl run otel-object-probe \\
  --namespace "${NAMESPACE}" \\
  --labels app=otel-object-probe \\
  --image "${const.BUSYBOX_IMAGE}" \\
  --restart Never \\
  --command -- sleep 180
"""),
                azure.AzCli(
                    "Print Collector pod and event records",
                    """
set +x
deadline=$((SECONDS + 120))
while :; do
  logs=$(kubectl --namespace "${NAMESPACE}" logs deployment/otel-collector --request-timeout=15s)
  if grep -Fq 'k8s.resource.name: Str(pods)' <<< "$logs" &&
     grep -Fq 'k8s.resource.name: Str(events)' <<< "$logs"; then
    printf '%s\\n' "$logs"
    break
  fi
  if (( SECONDS >= deadline )); then
    printf '%s\\n' "$logs"
    echo "FAILED COLLECTOR CHECK: expected both Pod and Event records" >&2
    exit 1
  fi
  sleep 5
done
"""),
                azure.DeleteResourceGroup(
                    RESOURCE_GROUP,
                    const.DEFAULT_SUBSCRIPTION_ID)
            ]
        }
    ]
}
