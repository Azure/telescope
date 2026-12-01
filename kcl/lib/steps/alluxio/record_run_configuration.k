import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

# RecordedNodePool is a pool written to configuration.json with its VM size's published network
# limit, the maximum bandwidth per VM across all NICs (the "Max Network Bandwidth" column in the
# size series' Network tab, e.g.
# https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dsv6-series#tab/sizenetwork).
schema RecordedNodePool:
    pool: azure.NodePool
    maxEgressMbpsPerVm: int

# RecordedNodePools are the pools whose sizes are written to configuration.json.
schema RecordedNodePools:
    support: RecordedNodePool
    worker: RecordedNodePool
    client: RecordedNodePool

WARP_NODE_POOLS = RecordedNodePools {
    support = RecordedNodePool {
        pool = azure.NodePool {
            name = "systempool"
            sku = "Standard_D8s_v6"
            count = 3
        }
        maxEgressMbpsPerVm = 12500
    }
    worker = RecordedNodePool {
        pool = azure.NodePool {
            name = "workerpool"
            sku = "Standard_D16s_v6"
            count = 1
        }
        maxEgressMbpsPerVm = 12500
    }
    client = RecordedNodePool {
        pool = azure.NodePool {
            name = "clientpool"
            sku = "Standard_D8s_v6"
            count = 1
        }
        maxEgressMbpsPerVm = 12500
    }
}

# RecordedBenchmark is the benchmark-specific part of configuration.json: the node pools, the
# worker page-store sizes and the version of the load-generating client. Callers pass their own;
# the default is the warp pipeline's record. clientVersionKey names the JSON field that holds
# clientVersion (warp_version for warp, curl_version for the S3 read pipeline, elbencho_version for
# the POSIX read pipeline). clientImage, when set, is the client's image in the Telescope registry; its
# digest is recorded with the Alluxio and operator digests.
schema RecordedBenchmark:
    nodePools: RecordedNodePools
    workerCache: str
    workerCacheReserved: str
    clientVersionKey: "warp_version" | "curl_version" | "elbencho_version"
    clientVersion: str
    clientImage: str = ""

WARP_BENCHMARK = RecordedBenchmark {
    nodePools = WARP_NODE_POOLS
    workerCache = "8Gi"
    workerCacheReserved = "1Gi"
    clientVersionKey = "warp_version"
    clientVersion = "1.3.1"
}

# The POSIX read pipeline's record, whose node pools the pipeline also creates. The worker pool is the cache
# pool of the Alluxio phase; the DACS phase creates a pool of the same size and SKU named DACS_NODE_POOL, with the
# DACS label and without the taint, so configuration.json (which records sizes, not names) describes both.
# The node counts shrink in a smoke run (posix_read.k).
POSIX_BENCHMARK = RecordedBenchmark {
    # Published per-VM network limits: D8s_v6 and D16ds_v6 are both 12,500 Mbps.
    nodePools = RecordedNodePools {
        # The system nodes run the cluster components, the Alluxio coordinator and etcd; 3 as in the warp
        # pipeline on the same SKU.
        support = RecordedNodePool {
            pool = azure.NodePool {
                name = "systempool"
                sku = "Standard_D8s_v6"
                count = POSIX_SYSTEM_COUNT
            }
            maxEgressMbpsPerVm = 12500
        }
        # D16ds_v6 has two 440 GiB local NVMe disks; Managed keeps AKS from taking one for an ephemeral OS
        # disk. The taint keeps other pods off the Alluxio workers' nodes.
        worker = RecordedNodePool {
            pool = azure.NodePool {
                name = "workerpool"
                sku = "Standard_D16ds_v6"
                count = POSIX_CACHE_COUNT
                taintPrefix = "alluxio"
                osDiskType = "Managed"
            }
            maxEgressMbpsPerVm = 12500
        }
        # One elbencho service pod per client node; the taint prefix matches the warp pipeline.
        client = RecordedNodePool {
            pool = azure.NodePool {
                name = "clientpool"
                sku = "Standard_D8s_v6"
                count = POSIX_CLIENT_COUNT
                taintPrefix = "warp"
            }
            maxEgressMbpsPerVm = 12500
        }
    }
    # Must equal pagestore.size and pagestore.reservedSize in kcl/alluxio/posix_read/cluster.yaml.
    workerCache = "396Gi"
    workerCacheReserved = "1Gi"
    clientVersionKey = "elbencho_version"
    # The elbencho release and its image in the Telescope registry (the pipeline's ELBENCHO_IMAGE).
    clientVersion = "3.0-37"
    clientImage = "telescope.azurecr.io/elbencho:v3.0-37"
}

RecordRunConfiguration = lambda serviceConnection: str, registryName: str, registrySubscription: str, alluxioImage: str, operatorImage: str, operatorChart: str, subscription: str, resourceGroup: str, cluster: str, location: str, storageAccount: str, workDir: str, resultDir: str, benchmark: RecordedBenchmark = WARP_BENCHMARK -> steps.Step {
    RecordRunConfiguration2(
        registryName = registryName,
        registrySubscription = registrySubscription,
        alluxioImage = alluxioImage,
        operatorImage = operatorImage,
        operatorChart = operatorChart,
        subscription = subscription,
        resourceGroup = resourceGroup,
        cluster = cluster,
        location = location,
        storageAccount = storageAccount,
        workDir = workDir,
        resultDir = resultDir,
        benchmark = benchmark,
        serviceConnection = serviceConnection
    )
}

RecordRunConfiguration2 = lambda \
    registryName: str, \
    registrySubscription: str, \
    alluxioImage: str, \
    operatorImage: str, \
    operatorChart: str, \
    subscription: str, \
    resourceGroup: str, \
    cluster: str, \
    location: str, \
    storageAccount: str, \
    workDir: str, \
    resultDir: str, \
    benchmark: RecordedBenchmark = WARP_BENCHMARK, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    registryHost = registryName + ".azurecr.io/"
    assert benchmark.clientImage == "" or benchmark.clientImage.startswith(registryHost), "clientImage must be in ${registryHost}, got ${benchmark.clientImage}"
    assert benchmark.clientImage == "" or benchmark.clientImage.endswith(benchmark.clientVersion), "clientImage ${benchmark.clientImage} must carry clientVersion ${benchmark.clientVersion}"
    clientDigest = """
client_digest="$(az acr repository show \\
    --name "${registryName}" \\
    --subscription "${registrySubscription}" \\
    --image "${benchmark.clientImage[len(registryHost):]}" | jq -er '.digest')"
images="$(jq --arg image "${benchmark.clientImage}" --arg digest "$client_digest" '. + {($image): $digest}' <<< "$images")"
""" if benchmark.clientImage else ""
    azure.AzCli(
        serviceConnection
        "Record run configuration and image digests"
        ShellSetup(workDir, resultDir) + """
alluxio_image="${alluxioImage}"
operator_image="${operatorImage}"
subscription="${subscription}"
resource_group="${resourceGroup}"
cluster="${cluster}"
location="${location}"
images='{}'
for image in "$alluxio_image" "$operator_image"; do
    tag="${ALLUXIO_TAG}"
    if [[ "$image" == "$operator_image" ]]; then tag="${OPERATOR_TAG}"; fi
    digest="$(az acr repository show \\
        --name "${registryName}" \\
        --subscription "${registrySubscription}" \\
        --image "\${image#*/}:$tag" | jq -er '.digest')"
    images="$(jq --arg image "$image:$tag" --arg digest "$digest" '. + {($image): $digest}' <<< "$images")"
done
${clientDigest}exists="$(az group exists \\
    --name "$resource_group" \\
    --subscription "$subscription")"
[[ "$exists" == false ]] || fail "Resource group already exists or could not be verified; refusing to provision into it"
echo '##vso[task.setvariable variable=SHOULD_CLEAN_UP_RESOURCE_GROUP]true'

jq -n \\
    --arg acr_name "${registryName}" --arg acr_subscription "${registrySubscription}" \\
    --arg alluxio_image "$alluxio_image" --arg operator_image "$operator_image" \\
    --arg resource_group "$resource_group" --arg subscription "$subscription" \\
    --arg cluster "$cluster" --arg location "$location" --arg storage_account "${storageAccount}" \\
    --argjson image_digests "$images" \\
    --arg operator_chart "${operatorChart}" \\
    --arg operator_version "${OPERATOR_TAG}" --arg ${benchmark.clientVersionKey} "${benchmark.clientVersion}" \\
    '$ARGS.named + {
        worker_cache: "${benchmark.workerCache}", worker_cache_reserved: "${benchmark.workerCacheReserved}",
        support_nodes: {count: ${benchmark.nodePools.support.pool.count}, sku: "${benchmark.nodePools.support.pool.sku}", max_egress_mbps_per_vm: ${benchmark.nodePools.support.maxEgressMbpsPerVm}},
        worker_nodes: {count: ${benchmark.nodePools.worker.pool.count}, sku: "${benchmark.nodePools.worker.pool.sku}", max_egress_mbps_per_vm: ${benchmark.nodePools.worker.maxEgressMbpsPerVm}},
        client_nodes: {count: ${benchmark.nodePools.client.pool.count}, sku: "${benchmark.nodePools.client.pool.sku}", max_egress_mbps_per_vm: ${benchmark.nodePools.client.maxEgressMbpsPerVm}}
    }' > "${resultDir}/configuration.json"
"""
    )
}
