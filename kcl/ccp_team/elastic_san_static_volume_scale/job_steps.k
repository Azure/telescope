import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

# Sets CLUSTER_ID, CLUSTER_SUBSCRIPTION, CLUSTER_RESOURCE_GROUP and
# CLUSTER_NAME. The create_cluster job starts with it too: the cluster it
# creates is named after the run, so every later job resolves the same ID.
resolveCluster = steps.Bash {
    displayName = "Resolve AKS cluster"
    bash = """
cluster_id="\${{ parameters.cluster_id }}"
if [[ "\${{ parameters.create_cluster }}" == True ]]; then
    cluster_id="/subscriptions/${const.DEFAULT_SUBSCRIPTION_ID}/resourceGroups/esan-static-$(Build.BuildId)/providers/Microsoft.ContainerService/managedClusters/esan-static-$(Build.BuildId)"
fi
echo "AKS cluster: $cluster_id"

# The cleanup job deletes the resource group named in this ID, so anything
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
    azure.AzCli(
        const.DEFAULT_SERVICE_CONNECTION,
        "Convert kubeconfig for Azure CLI login",
        "kubelogin convert-kubeconfig -l azurecli")
]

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
