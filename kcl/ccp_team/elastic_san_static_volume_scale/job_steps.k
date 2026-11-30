import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

# Sets CLUSTER_ID, CLUSTER_SUBSCRIPTION, CLUSTER_RESOURCE_GROUP and
# CLUSTER_NAME. The create_cluster stage starts with it too: the cluster it
# creates is named after the run, so every later job resolves the same ID.
resolveCluster = steps.Bash {
    displayName = "Resolve AKS cluster"
    bash = """
cluster_id="\${{ parameters.cluster_id }}"
if [[ "\${{ parameters.create_cluster }}" == True ]]; then
    cluster_id="/subscriptions/${const.DEFAULT_SUBSCRIPTION_ID}/resourceGroups/esan-static-$(Build.BuildId)/providers/Microsoft.ContainerService/managedClusters/esan-static-$(Build.BuildId)"
elif [[ "$cluster_id" == none ]]; then
    echo "Set cluster_id, or select create_cluster to create a cluster" >&2
    exit 1
fi
echo "AKS cluster: $cluster_id"

# /subscriptions/<subscription>/resourceGroups/<group>/providers/Microsoft.ContainerService/managedClusters/<name>
IFS=/ read -r _ _ subscription _ resource_group _ _ _ name <<< "$cluster_id"
echo "##vso[task.setvariable variable=CLUSTER_ID]$cluster_id"
echo "##vso[task.setvariable variable=CLUSTER_SUBSCRIPTION]$subscription"
echo "##vso[task.setvariable variable=CLUSTER_RESOURCE_GROUP]$resource_group"
echo "##vso[task.setvariable variable=CLUSTER_NAME]$name"
"""
}

# Every job that touches the cluster starts with these. The last step sets
# CLUSTER_LABEL (the telescope-cluster label on every object this pipeline
# creates) and the high-water marks DISK_TOTAL and ATTACHED_TOTAL: volume
# indexes below them are already bound and attached.
prepareCluster = [
    resolveCluster
    steps.Task {
        task = "KubeloginInstaller@0"
        displayName = "Install kubelogin"
    }
    azure.GetCredentials(const.DEFAULT_SERVICE_CONNECTION, "$(CLUSTER_NAME)", "$(CLUSTER_RESOURCE_GROUP)", "$(CLUSTER_SUBSCRIPTION)")
    # The kubeconfig of a cluster with Microsoft Entra ID asks for an interactive
    # login. This makes kubectl log in as the Azure CLI of the task it runs in,
    # which is why every kubectl step is an AzCli step.
    azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Convert kubeconfig for Azure CLI login", script = "kubelogin convert-kubeconfig -l azurecli")
    azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Read cluster and scale state", script = """
cluster_uid=$(az aks show --name "$(CLUSTER_NAME)" --resource-group "$(CLUSTER_RESOURCE_GROUP)" --subscription "$(CLUSTER_SUBSCRIPTION)" --query resourceUid --output tsv)
# No ConfigMap yet means nothing was provisioned here: both totals are 0.
read -r disk_total attached_total <<< "$(kubectl get configmap telescope-esan-static-scale --namespace kube-system --ignore-not-found --output jsonpath='{.data.diskTotal} {.data.attachedTotal}')"

# xtrace would print each logging command a second time.
set +x
echo "##vso[task.setvariable variable=CLUSTER_LABEL]$(printf '%s' "$cluster_uid" | sha256sum | cut --characters 1-12)"
echo "##vso[task.setvariable variable=DISK_TOTAL]\${disk_total:-0}"
echo "##vso[task.setvariable variable=ATTACHED_TOTAL]\${attached_total:-0}"
""")
]

# The last step of a job: writes the totals the next run's prepareCluster
# reads. It runs only if every step before it succeeded, so a failed run leaves
# the totals as they were and can be queued again with the same target.
recordScaleState = lambda diskTotal: str, attachedTotal: str -> steps.Step {
    azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Record scale state", script = """
kubectl create configmap telescope-esan-static-scale --namespace kube-system \\
    --from-literal diskTotal="${diskTotal}" --from-literal attachedTotal="${attachedTotal}" \\
    --dry-run=client --output yaml \\
    | kubectl apply --server-side --force-conflicts --field-manager telescope-esan-static --filename -
""")
}
