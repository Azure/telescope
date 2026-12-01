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
fi
echo "AKS cluster: $cluster_id"

# The cleanup stage deletes the resource group named in this ID, so anything
# but a whole AKS resource ID is rejected. Azure prints some segments in lower
# case (resourcegroups), hence nocasematch.
shopt -s nocasematch
if [[ ! "$cluster_id" =~ ^/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\\.ContainerService/managedClusters/[^/]+$ ]]; then
    echo "FAILED ELASTIC SAN SCALE CHECK: cluster_id '$cluster_id' is not /subscriptions/<subscription>/resourceGroups/<group>/providers/Microsoft.ContainerService/managedClusters/<name>; set cluster_id or select create_cluster" >&2
    exit 1
fi
# Splits the ID at each "/"; the segments read into _ are the fixed words.
IFS=/ read -r _ _ subscription _ resource_group _ _ _ cluster_name <<< "$cluster_id"
echo "##vso[task.setvariable variable=CLUSTER_ID]$cluster_id"
echo "##vso[task.setvariable variable=CLUSTER_SUBSCRIPTION]$subscription"
echo "##vso[task.setvariable variable=CLUSTER_RESOURCE_GROUP]$resource_group"
echo "##vso[task.setvariable variable=CLUSTER_NAME]$cluster_name"
"""
}

# Every job that touches the cluster starts with these. The last step sets the
# high-water marks VOLUME_TOTAL and ATTACHED_TOTAL: volume indexes below them
# are already bound and attached.
prepareCluster = [
    resolveCluster
    steps.Task {
        task = "KubeloginInstaller@0"
        displayName = "Install kubelogin"
    }
    azure.GetCredentials(
        const.DEFAULT_SERVICE_CONNECTION,
        "$(CLUSTER_NAME)",
        "$(CLUSTER_RESOURCE_GROUP)",
        "$(CLUSTER_SUBSCRIPTION)")
    # The kubeconfig of a cluster with Microsoft Entra ID asks for an interactive
    # login. This makes kubectl log in as the Azure CLI of the task it runs in,
    # which is why every kubectl step is an AzCli step.
    azure.AzCli(
        const.DEFAULT_SERVICE_CONNECTION,
        "Convert kubeconfig for Azure CLI login",
        "kubelogin convert-kubeconfig -l azurecli")
    azure.AzCli(
        const.DEFAULT_SERVICE_CONNECTION,
        "Read scale state",
        """
scale_state=$(kubectl get configmap telescope-esan-static-scale \\
    --namespace kube-system \\
    --ignore-not-found \\
    --output jsonpath='{.data.volumeTotal} {.data.attachedTotal}')
# No ConfigMap yet means nothing was provisioned here: both totals are 0.
if [[ ! "\${scale_state:-0 0}" =~ ^[0-9]+\\ [0-9]+$ ]]; then
    echo "FAILED ELASTIC SAN SCALE CHECK: ConfigMap kube-system/telescope-esan-static-scale holds '$scale_state' instead of volumeTotal and attachedTotal" >&2
    exit 1
fi
read -r volume_total attached_total <<< "\${scale_state:-0 0}"

# xtrace would print each logging command a second time.
set +x
echo "##vso[task.setvariable variable=VOLUME_TOTAL]$volume_total"
echo "##vso[task.setvariable variable=ATTACHED_TOTAL]$attached_total"
""")
]

# The last step of a job: writes the totals the next run's prepareCluster
# reads. It runs only if every step before it succeeded, so a failed run leaves
# the totals as they were and can be queued again with the same target.
recordScaleState = lambda volumeTotal: str, attachedTotal: str -> steps.Step {
    azure.AzCli(
        const.DEFAULT_SERVICE_CONNECTION,
        "Record scale state",
        """
kubectl create configmap telescope-esan-static-scale \\
    --namespace kube-system \\
    --from-literal volumeTotal="${volumeTotal}" \\
    --from-literal attachedTotal="${attachedTotal}" \\
    --dry-run=client \\
    --output yaml \\
    | kubectl apply \\
        --server-side \\
        --force-conflicts \\
        --field-manager telescope-esan-static \\
        --filename -
""")
}

# The Bash that applies every manifest file in `directory`, for the bind and
# the attach step.
applyManifests = lambda directory: str -> str {
    """\
# One kubectl per file, four at a time; four is untuned. kubectl prints one
# line per object, which is dropped; its errors still reach the log.
find "${directory}" -name '*.yaml' -print0 \\
    | xargs --null --max-args 1 --max-procs 4 \\
        kubectl apply \\
            --server-side \\
            --force-conflicts \\
            --field-manager telescope-esan-static \\
            --filename \\
    > /dev/null"""
}
