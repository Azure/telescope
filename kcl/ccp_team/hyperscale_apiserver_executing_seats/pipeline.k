import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure
import lib.steps.common
import lib.steps.k8s

SUBSCRIPTION_ID = "b8ceb4e5-f05b-4562-a9f5-14acb1f24219"
RESOURCE_GROUP = "$(RUN_ID)"
LOCATION = "southeastasia"
KPERF_IMAGE = "ghcr.io/liyu-ma/kperf:secret-ingestion-20261208@sha256:7a028e1956c82713fccfc152407fc54f1c76fd1394855d31a61fc04bbf3fa0d5"

schema Cl2Config:
    nodeCount: int
    driverCount: int
    memoryRequest: str
    cpuRequest: int = 6
    qps: int = 4000
    burst: int = 8000
    podsPerNode: int = 4
    bigGroupSize: int = 1
    mediumGroupSize: int = 1
    smallGroupSize: int = 1
    workloadNodes: int = 0

# Preserve per-tier concurrency; H2/H4 fit two drivers per runner node.
# H8 uses larger runners to accommodate 96 GiB per CL2 driver.
CL2_CONFIGS: {str: Cl2Config} = {
    "H2": Cl2Config {
        nodeCount = 1
        driverCount = 2
        memoryRequest = "24Gi"
    }
    "H4": Cl2Config {
        nodeCount = 2
        driverCount = 4
        memoryRequest = "24Gi"
    }
    "H8": Cl2Config {
        nodeCount = 8
        driverCount = 8
        memoryRequest = "96Gi"
        cpuRequest = 12
        qps = 350
        burst = 100
        podsPerNode = 28
        workloadNodes = 18000
    }
}

makeCreateClusterScript = lambda size: str, cluster: str -> str {
    """
az extension add --name aks-preview --version 20.0.0b6 --allow-preview true --yes

az aks create \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --resource-group "${RESOURCE_GROUP}" \\
    --name "${cluster}" \\
    --location "${LOCATION}" \\
    --kubernetes-version "1.36" \\
    --node-os-upgrade-channel none \\
    --dns-name-prefix "${cluster}-dns" \\
    --tier standard \\
    --enable-managed-identity \\
    --enable-aad \\
    --enable-azure-rbac \\
    --disable-local-accounts \\
    --generate-ssh-keys \\
    --nodepool-name systempool \\
    --node-count 3 \\
    --node-vm-size Standard_D8dS_v4 \\
    --max-pods 250 \\
    --network-plugin azure \\
    --network-plugin-mode overlay \\
    --pod-cidr 10.64.0.0/10 \\
    --service-cidr 10.0.0.0/16 \\
    --dns-service-ip 10.0.0.10 \\
    --outbound-type managedNATGateway \\
    --nat-gateway-managed-outbound-ip-count 10 \\
    --tags SkipAKSCluster=true \\
    --control-plane-scaling-size ${size} \\
    --yes
"""
}

# Builds the benchmarking job for one scaling size. Kept as a lambda (not inlined
# into the stages comprehension below) so the per-size locals are defined once
# and reused across steps — a list
# comprehension can't declare locals, which would force repeating those expressions.
makeBenchmarkingJob = lambda size: str -> job.Job {
    cluster = "stg-${size}-hyperscale-apiserver-seats"
    cl2Directory = "kcl/ccp_team/hyperscale_apiserver_executing_seats"
    cl2Config = CL2_CONFIGS[size]
    cl2Pool = azure.NodePool {
        name = "cl2pool"
        sku = "Standard_D32d_v4" if size == "H8" else "Standard_D16dS_v4"
        count = cl2Config.nodeCount
        taintPrefix = "cl2pool"
    }
    kwokPool = azure.NodePool {
        name = "kwokpool"
        sku = "Standard_D8_v3"
        count = 74 if size == "H8" else 60
        taintPrefix = "kwok"
        labels = "kwok=true"
    }
    createClusterScript = makeCreateClusterScript(size, cluster)
    job.Job {
        job = "benchmarking"
        displayName = "Benchmarking"
        timeoutInMinutes = 600

        steps = [
            common.SetRunId(),
            common.InstallPythonDependencies(),
            steps.Task {
                task = "KubeloginInstaller@0"
                displayName = "Install kubelogin"
            },
            azure.Login(
                const.DEFAULT_SERVICE_CONNECTION,
                SUBSCRIPTION_ID,
                LOCATION
            ),
            azure.CreateResourceGroup(
                const.DEFAULT_SERVICE_CONNECTION,
                RESOURCE_GROUP,
                LOCATION,
                SUBSCRIPTION_ID
            ),
            azure.AzCli(
                const.DEFAULT_SERVICE_CONNECTION,
                "Create cluster",
                createClusterScript),
            azure.GetCredentials(
                const.DEFAULT_SERVICE_CONNECTION,
                cluster,
                RESOURCE_GROUP,
                SUBSCRIPTION_ID),
            azure.AzCli(
                const.DEFAULT_SERVICE_CONNECTION,
                "Convert kubeconfig to Entra ID login",
                "kubelogin convert-kubeconfig -l azurecli"),
            azure.CreateNodePool(
                const.DEFAULT_SERVICE_CONNECTION,
                cluster,
                RESOURCE_GROUP,
                SUBSCRIPTION_ID,
                cl2Pool),
            if size == "H8":
                azure.CreateNodePool(
                    const.DEFAULT_SERVICE_CONNECTION,
                    cluster,
                    RESOURCE_GROUP,
                    SUBSCRIPTION_ID,
                    azure.NodePool {
                        name = "kperfpool"
                        sku = "Standard_D8ds_v4"
                        count = 1
                        taintPrefix = "kperf"
                    }),
            azure.CreateNodePool(
                const.DEFAULT_SERVICE_CONNECTION,
                cluster,
                RESOURCE_GROUP,
                SUBSCRIPTION_ID,
                kwokPool),
            *k8s.CreateKwokNodes(
                const.DEFAULT_SERVICE_CONNECTION,
                22000 if size == "H8" else 15000,
                continueOnError = True,
                params = {
                    "node-manifest-path": "$(Pipeline.Workspace)/s/kcl/ccp_team/hyperscale_apiserver_executing_seats/kwok-node.yaml"
                    "nodes-per-controller": "100"
                    "node-selector": "kwok=true"
                    "node-lease-duration-seconds": "60"
                    "validate-success-threshold": "0.9"
                    "log-level": "WARNING"
                    # Preserve the experiment's shared create-attempt rate across workers.
                    "node-create-workers": "8"
                    "node-create-qps": "20"
                    if size == "H8":
                        "pod-play-stage-parallelism": "150"
                        # Reserve scheduling headroom for high-density workloads.
                        "node-pods": "300"
                }),
            if size == "H8":
                azure.AzCli(
                    const.DEFAULT_SERVICE_CONNECTION,
                    "Prepare kperf Secret service account and configuration",
                    """
set -euo pipefail
mkdir -p "$(Build.ArtifactStagingDirectory)/kperf-secrets"
kubectl get prioritylevelconfiguration global-default
kubectl apply -f "$(Pipeline.Workspace)/s/${cl2Directory}/kperf-rbac.yaml"
kubectl create configmap kperf-secrets \\
  --namespace=kperf-secrets \\
  --from-file="$(Pipeline.Workspace)/s/${cl2Directory}/kperf-secrets.yaml" \\
  --dry-run=client -o yaml | kubectl apply -f -
"""),
            steps.Bash {
                displayName = "Render CL2 manifest"
                workingDirectory = "$(Pipeline.Workspace)/s/${cl2Directory}"
                bash = """
set -euo pipefail
render_manifest() {
  local source_path="$1"
  local driver_count="$2"
  local namespace="$3"
  local rbac_name="$4"
  local output_path="$5"
  local throughput="$6"
  sed \\
    -e "s/__CL2_DRIVER_COUNT__/$driver_count/g" \\
    -e "s/__CL2_NAMESPACE__/$namespace/g" \\
    -e "s/__CL2_RBAC_NAME__/$rbac_name/g" \\
    -e "s/__CL2_LOAD_TEST_THROUGHPUT__/$throughput/g" \\
    -e 's/__CL2_WORKLOAD_NODES__/${cl2Config.workloadNodes}/g' \\
    -e 's/__CL2_MEMORY_REQUEST__/${cl2Config.memoryRequest}/g' \\
    -e 's/__CL2_CPU_REQUEST__/${cl2Config.cpuRequest}/g' \\
    -e 's/__CL2_QPS__/${cl2Config.qps}/g' \\
    -e 's/__CL2_BURST__/${cl2Config.burst}/g' \\
    -e 's/__CL2_PODS_PER_NODE__/${cl2Config.podsPerNode}/g' \\
    -e 's/__CL2_BIG_GROUP_SIZE__/${cl2Config.bigGroupSize}/g' \\
    -e 's/__CL2_MEDIUM_GROUP_SIZE__/${cl2Config.mediumGroupSize}/g' \\
    -e 's/__CL2_SMALL_GROUP_SIZE__/${cl2Config.smallGroupSize}/g' \\
    "$source_path" > "$output_path"

  if grep -q '__CL2_[A-Z_]*__' "$output_path"; then
    echo "Unresolved CL2 template placeholders in $output_path" >&2
    exit 1
  fi
}

render_manifest cl2.yaml ${cl2Config.driverCount} clusterloader2 cl2 cl2-rendered.yaml ${300 if size == "H8" else 750}
""" + ("""
sed \\
  -e 's|__KPERF_IMAGE__|${KPERF_IMAGE}|g' \\
  -e 's/__BUILD_ID__/$(Build.BuildId)/g' \\
  kperf-job.yaml > kperf-rendered.yaml
""" if size == "H8" else "")
            },
            k8s.RunClusterLoader2(
                const.DEFAULT_SERVICE_CONNECTION,
                manifest = "${cl2Directory}/cl2-rendered.yaml",
                delayedManifest = "${cl2Directory}/kperf-rendered.yaml" if size == "H8" else ""),
            if size == "H8":
                azure.AzCli(
                    const.DEFAULT_SERVICE_CONNECTION,
                    "Collect kperf Job logs and status",
                    """
set -euo pipefail
mkdir -p "$(Build.ArtifactStagingDirectory)/kperf-secrets"
kubectl get job kperf-secrets --namespace=kperf-secrets -o json \\
  > "$(Build.ArtifactStagingDirectory)/kperf-secrets/job.json"
kubectl logs job/kperf-secrets --namespace=kperf-secrets --container=kperf \\
  > "$(Build.ArtifactStagingDirectory)/kperf-secrets/runner.log"
cat "$(Build.ArtifactStagingDirectory)/kperf-secrets/runner.log"
""",
                    condition = "always()"),
            if size == "H8":
                steps.Task {
                    task = "PublishPipelineArtifact@1"
                    displayName = "Publish kperf Secret results"
                    condition = "always()"
                    inputs = {
                        targetPath = "$(Build.ArtifactStagingDirectory)/kperf-secrets"
                        artifact = "kperf-secrets"
                    }
                },
            k8s.PrintCl2PodLogs(
                const.DEFAULT_SERVICE_CONNECTION,
                "clusterloader2"),
            azure.DeleteResourceGroupAsync(
                const.DEFAULT_SERVICE_CONNECTION,
                RESOURCE_GROUP,
                SUBSCRIPTION_ID,
                condition = "and(always(), not(\${{ parameters.keep_cluster }}))")
        ]
    }
}

output = ap.Pipeline {
    name = "Hyperscale API Server Executing Seats"

    parameters = [
        ap.Parameter {
            name = "keep_cluster"
            displayName = "Keep cluster after benchmark"
            type = "boolean"
            default = False
        }
    ]

    # One stage per scaling size; all three run in a single pipeline execution.
    stages = [
        ap.Stage {
            stage = size
            displayName = size
            jobs = [makeBenchmarkingJob(size)]
        } for size in ["H2", "H4", "H8"]
    ]
}
