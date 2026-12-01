import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

InstallOperator = lambda serviceConnection: str, registryName: str, registrySubscription: str, operatorImage: str, operatorChart: str, workDir: str, resultDir: str -> steps.Step {
    InstallOperator2(
        registryName = registryName,
        registrySubscription = registrySubscription,
        operatorImage = operatorImage,
        operatorChart = operatorChart,
        workDir = workDir,
        resultDir = resultDir,
        serviceConnection = serviceConnection
    )
}

InstallOperator2 = lambda \
    registryName: str, \
    registrySubscription: str, \
    operatorImage: str, \
    operatorChart: str, \
    workDir: str, \
    resultDir: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    azure.AzCli(
        serviceConnection
        "Install the Alluxio operator"
        ShellSetup(workDir, resultDir) + SecretCommands(workDir) + """
login_server="$(az acr show --name "${registryName}" --subscription "${registrySubscription}" | jq -er '.loginServer')"
registry_token="$(private_command az acr login \\
    --name "${registryName}" \\
    --subscription "${registrySubscription}" \\
    --expose-token --query accessToken --output tsv)"
printf '%s' "$registry_token" |
    private_command helm registry login "$login_server" \\
        --username 00000000-0000-0000-0000-000000000000 \\
        --password-stdin --registry-config "${workDir}/helm-registry.json" > /dev/null
unset registry_token
jq -n --arg image "${operatorImage}" --arg tag "${OPERATOR_TAG}" \\
    '{global: {image: $image, imageTag: $tag, imagePullSecrets: ["alluxio-acr"]}}' > "${workDir}/operator-values.json"
helm install operator "${operatorChart}" \\
    --version "${OPERATOR_TAG}" \\
    --registry-config "${workDir}/helm-registry.json" \\
    --namespace alluxio-operator \\
    --create-namespace \\
    --values "${workDir}/operator-values.json" \\
    --wait
for crd in alluxioclusters licenses underfilesystems; do
    kubectl wait --for=condition=Established \\
        "crd/$crd.k8s-operator.alluxio.com" --timeout=120s
done
"""
        stepName = "alluxio_operator"
    )
}

CreateAlluxioCluster = lambda serviceConnection: str, alluxioImage: str, manifest: str, licenseManifest: str, workDir: str, resultDir: str -> steps.Step {
    CreateAlluxioCluster2(
        alluxioImage = alluxioImage,
        manifest = manifest,
        licenseManifest = licenseManifest,
        workDir = workDir,
        resultDir = resultDir,
        serviceConnection = serviceConnection
    )
}

CreateAlluxioCluster2 = lambda \
    alluxioImage: str, \
    manifest: str, \
    licenseManifest: str, \
    workDir: str, \
    resultDir: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    azure.AzCli(
        serviceConnection
        "Create Alluxio and apply the deployment license"
        ShellSetup(workDir, resultDir) + ResourceCommands(workDir) + REDACT_OUTPUT + """
require_secret ALLUXIO_LICENSE_STRING
patch="$(jq -n --arg image "${alluxioImage}" --arg tag "${ALLUXIO_TAG}" \\
    '{spec: {image: $image, imageTag: $tag}}')"
cluster="$(kubectl patch --local --type=merge -f "${manifest}" -p "$patch" -o yaml)"
printf '%s\\n' "$cluster" | kubectl create --dry-run=server --validate=strict -f - > /dev/null
printf '%s\\n' "$cluster" | kubectl create -f - > /dev/null
license="$(jq -n '{spec: {licenseString: env.ALLUXIO_LICENSE_STRING}}' |
    kubectl patch --local --type=merge -f "${licenseManifest}" \\
        --patch-file /dev/stdin -o yaml 2> >(redact >&2))"
printf '%s\\n' "$license" |
    kubectl create --dry-run=server --validate=strict -f - > /dev/null 2> >(redact >&2)
printf '%s\\n' "$license" | kubectl create -f - > /dev/null 2> >(redact >&2)
unset license
wait_phase license alluxio-license phase Completed
wait_phase alluxiocluster alluxio phase Ready
for pod in alluxio-coordinator-0 alluxio-worker-0; do
    kubectl wait -n alx-ns --for=condition=Ready "pod/$pod" --timeout=600s
done
"""
        stepName = "alluxio_cluster"
        env = {ALLUXIO_LICENSE_STRING = "$(ALLUXIO_LICENSE_STRING)"}
    )
}

MountBlobStorage = lambda serviceConnection: str, storageAccount: str, container: str, sasVariable: str, mountPath: str, manifest: str, workDir: str, resultDir: str -> steps.Step {
    MountBlobStorage2(
        storageAccount = storageAccount,
        container = container,
        sasVariable = sasVariable,
        mountPath = mountPath,
        manifest = manifest,
        workDir = workDir,
        resultDir = resultDir,
        serviceConnection = serviceConnection
    )
}

MountBlobStorage2 = lambda \
    storageAccount: str, \
    container: str, \
    sasVariable: str, \
    mountPath: str, \
    manifest: str, \
    workDir: str, \
    resultDir: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    # The UFS resource is named after the mount path: /blob becomes alluxio-blob.
    ufsName = "alluxio" + mountPath.replace("/", "-")
    azure.AzCli(
        serviceConnection
        "Mount Azure Blob at ${mountPath}"
        ShellSetup(workDir, resultDir) + ResourceCommands(workDir) + REDACT_OUTPUT + """
require_secret BLOB_SAS
ufs="$(jq -n --arg account "${storageAccount}" '{
    metadata: {name: "${ufsName}"},
    spec: {mountPath: "${mountPath}",
           path: ("abfs://" + $account + ".blob.core.windows.net/${container}/"),
           mountOptions: {"alluxio.underfs.abfs.sas.token": env.BLOB_SAS}}
}' | kubectl patch --local --type=merge -f "${manifest}" \\
    --patch-file /dev/stdin -o yaml 2> >(redact >&2))"
printf '%s\\n' "$ufs" |
    kubectl create --dry-run=server --validate=strict -f - > /dev/null 2> >(redact >&2)
printf '%s\\n' "$ufs" | kubectl create -f - > /dev/null 2> >(redact >&2)
unset ufs
wait_phase ufs ${ufsName} phase Ready
kubectl exec -n alx-ns alluxio-coordinator-0 \\
    -c alluxio-coordinator -- alluxio fs ls ${mountPath} | redact
"""
        stepName = "alluxio_mount" + mountPath.replace("/", "_")
        # Mapped to BLOB_SAS so the script and redact() handle every mount's token alike.
        env = {BLOB_SAS = "$(${sasVariable})"}
    )
}
