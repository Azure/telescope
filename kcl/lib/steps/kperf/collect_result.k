import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

# CollectKperfResult collects cloud info via az aks show, checks error rate,
# and writes the formatted result to outputPath for upload.
CollectKperfResult = lambda serviceConnection: str, subscription: str, resourceGroup: str, cluster: str, benchmarkSubcmdArgs: str, flowcontrol: str, errorRateThreshold: float = 0.1, inputPath: str = "/tmp/tmp_results.json", outputPath: str = "/tmp/run-result.json" -> steps.Step {
    CollectKperfResult2(
        subscription = subscription,
        resourceGroup = resourceGroup,
        cluster = cluster,
        benchmarkSubcmdArgs = benchmarkSubcmdArgs,
        flowcontrol = flowcontrol,
        errorRateThreshold = errorRateThreshold,
        inputPath = inputPath,
        outputPath = outputPath,
        serviceConnection = serviceConnection
    )
}

CollectKperfResult2 = lambda \
    subscription: str, \
    resourceGroup: str, \
    cluster: str, \
    benchmarkSubcmdArgs: str, \
    flowcontrol: str, \
    errorRateThreshold: float = 0.1, \
    inputPath: str = "/tmp/tmp_results.json", \
    outputPath: str = "/tmp/run-result.json", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    azure.AzCli(serviceConnection, "Collect kperf benchmark result", """
TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")

# Collect cloud info
aks_info=$(az aks show --resource-group "${resourceGroup}" --name "${cluster}" --subscription "${subscription}" --output json)
cloud_info=$(jq -n \\
  --arg cloud "azure" \\
  --arg region "$(echo $aks_info | jq -r .location)" \\
  --arg fqdn "$(echo $aks_info | jq -r .fqdn)" \\
  --arg k8s_version "$(echo $aks_info | jq -r .currentKubernetesVersion)" \\
  --arg sku_tier "$(echo $aks_info | jq -r .sku.tier)" \\
  --arg subscription "${subscription}" \\
  --arg cluster_id "$(echo $aks_info | jq -r .resourceUid)" \\
  '{
    cloud: $cloud,
    region: $region,
    fqdn: $fqdn,
    k8s_version: $k8s_version,
    sku_tier: $sku_tier,
    subscription: $subscription,
    cluster_id: $cluster_id
  }')

# runkperf bench output: { description, loadSpec, result: {...}, info }  → extract .result
# kperf rg run  output: { total, duration, errors, ... }                 → pass-through
jq 'if has("result") then .result else . end' "${inputPath}" > "${inputPath}.norm"
mv "${inputPath}.norm" "${inputPath}"

# Check for errors and print error details if error rate exceeds threshold
# Error rate = failures / (successes + failures)
#   .total       = successful requests (does NOT include errors)
#   .errorStats  = per-type failure counts (omitempty; // {} fallback when absent)
error_rate_too_high=$(jq -r --argjson t "${errorRateThreshold}" '
  ([.errorStats // {} | .[]] | add // 0) as $errs
  | (.total // 0) as $ok
  | ($ok + $errs) as $done
  | if $done > 0 then ($errs / $done) > $t else false end
' "${inputPath}")

if [[ "$error_rate_too_high" == "true" ]]; then
  echo "Error rate exceeds ${errorRateThreshold}, errorStats summary:"
  jq -c '.errorStats // {}' "${inputPath}"
  echo "Error details (first 100):"
  # errorStats only has counts; pull actual URL/message from .errors
  jq -r --arg rid "$(RUN_ID)" \\
    '.errors // [] | .[0:100] | map(. + {run_id: $rid, cloud: "azure"}) | .[]' \\
    "${inputPath}"
fi

# Collect final result
cat ${inputPath} \\
  | jq 'del(.errors)' \\
  | jq -c --argjson ci "$cloud_info" '{ cloud: $ci.cloud, region: $ci.region, fqdn: $ci.fqdn, k8s_version: $ci.k8s_version, sku_tier: $ci.sku_tier, subscription: $ci.subscription, cluster_id: $ci.cluster_id, flowcontrol: "${flowcontrol}", benchmarkSubcmdArgs: "${benchmarkSubcmdArgs}" } + . | { result: . }' \\
  | jq -c '. + { timestamp: "'"$TIMESTAMP"'", run_id: "$(RUN_ID)", run_url: "$(System.TeamFoundationCollectionUri)$(System.TeamProject)/_build/results?buildId=$(Build.BuildId)", pipeline: "$(Build.DefinitionName)" }' \\
  > ${outputPath}

echo "Collected result:"
cat ${outputPath} | jq .
""")
}
