import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure
import lib.steps.common


# resolveCluster, prepareCluster and recordScaleState are in job_steps.k.
output = ap.Pipeline {
    pool = const.DEFAULT_POOL
    parameters = [
        ap.Parameter {
            name = "create_cluster"
            displayName = "Create the AKS cluster first (cluster_id is ignored)"
            type = "boolean"
            default = False
        }
        ap.Parameter {
            name = "cluster_id"
            displayName = "Existing AKS ARM resource ID"
            type = "string"
            default = "none"
        }
        ap.Parameter {
            name = "run_provision_disk"
            displayName = "Provision disks and bind PV/PVCs"
            type = "boolean"
            default = False
        }
        ap.Parameter {
            name = "run_attach_pod"
            displayName = "Create Deployments and attach Pods"
            type = "boolean"
            default = False
        }
        ap.Parameter {
            name = "run_cleanup_resource_group"
            displayName = "Delete the AKS resource group after the run"
            type = "boolean"
            default = False
        }
        ap.Parameter {
            name = "disk_target_total"
            displayName = "Desired total Bound Elastic SAN disks"
            type = "number"
            default = 40000
        }
        ap.Parameter {
            name = "attach_target_total"
            displayName = "Desired total attached Deployment Pods"
            type = "number"
            default = 40000
        }
    ]
    stages = [
        # Not usable yet: run the pipeline on an existing cluster (cluster_id).
        # The cluster is created in the default Telescope subscription, the
        # only one whose storage write rate limit has been raised. The service
        # connection cannot create role assignments there, so "Let the CSI
        # driver use the Elastic SANs" fails until it is given that permission.
        ap.Stage {
            stage = "create_cluster"
            displayName = "Create AKS cluster"
            condition = "and(succeeded(), \${{ parameters.create_cluster }})"
            jobs = [
                job.Job {
                    job = "create"
                    displayName = "Create AKS cluster with Elastic SAN"
                    steps = [
                        resolveCluster
                        azure.CreateResourceGroup(const.DEFAULT_SERVICE_CONNECTION, "$(CLUSTER_RESOURCE_GROUP)", "southeastasia", "$(CLUSTER_SUBSCRIPTION)")
                        azure.CreateVNet(const.DEFAULT_SERVICE_CONNECTION, "$(CLUSTER_RESOURCE_GROUP)", "aks-vnet", "10.224.0.0/12", "$(CLUSTER_SUBSCRIPTION)")
                        azure.CreateSubnet(const.DEFAULT_SERVICE_CONNECTION, "$(CLUSTER_RESOURCE_GROUP)", "aks-vnet", "nodes", "10.224.0.0/20", "$(CLUSTER_SUBSCRIPTION)")
                        azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Create AKS cluster", script = """
az extension add \\
    --upgrade \\
    --name k8s-extension

# A volume group admits a subnet only through its Storage service endpoint.
az network vnet subnet update \\
    --ids "$(createSubnet_nodes.NODES_SUBNET_ID)" \\
    --service-endpoints Microsoft.Storage

# The subscription requires clusters to authenticate with Microsoft Entra ID.
# 10 nodes of 250 Pods hold 2,500 attached Pods and use little of the
# subscription's quota. Change the count in a pull request if a run needs more.
az aks create \\
    --name "$(CLUSTER_NAME)" \\
    --resource-group "$(CLUSTER_RESOURCE_GROUP)" \\
    --subscription "$(CLUSTER_SUBSCRIPTION)" \\
    --tier standard \\
    --enable-aad \\
    --enable-azure-rbac \\
    --disable-local-accounts \\
    --generate-ssh-keys \\
    --network-plugin azure \\
    --network-plugin-mode overlay \\
    --vnet-subnet-id "$(createSubnet_nodes.NODES_SUBNET_ID)" \\
    --node-count 10 \\
    --node-vm-size Standard_D8ds_v6 \\
    --max-pods 250 \\
    --enable-azure-container-storage elasticSan
""")
                        azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Let the CSI driver use the Elastic SANs", script = """
# The Elastic SAN CSI driver calls Azure as the kubelet identity, and the SANs
# are in the node resource group.
read -r kubelet_object_id node_resource_group <<< "$(az aks show \\
    --name "$(CLUSTER_NAME)" \\
    --resource-group "$(CLUSTER_RESOURCE_GROUP)" \\
    --subscription "$(CLUSTER_SUBSCRIPTION)" \\
    --query "join(' ', [identityProfile.kubeletidentity.objectId, nodeResourceGroup])" \\
    --output tsv)"
az role assignment create \\
    --assignee-object-id "$kubelet_object_id" \\
    --assignee-principal-type ServicePrincipal \\
    --role "Azure Container Storage Operator" \\
    --scope "/subscriptions/$(CLUSTER_SUBSCRIPTION)/resourceGroups/$node_resource_group"
""")
                        azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Raise CSI sidecar memory limits", script = """
az extension add \\
    --upgrade \\
    --name k8s-extension

# With their default memory limits the CSI sidecars are OOM-killed once the
# cluster has tens of thousands of volumes, and Pods stop attaching.
az k8s-extension update \\
    --cluster-type managedClusters \\
    --cluster-name "$(CLUSTER_NAME)" \\
    --resource-group "$(CLUSTER_RESOURCE_GROUP)" \\
    --subscription "$(CLUSTER_SUBSCRIPTION)" \\
    --name acstor \\
    --yes \\
    --config csiDriverConfigs.azuresan-csi-driver.values.resources.csiAttacher.limits.memory=2Gi \\
    --config csiDriverConfigs.azuresan-csi-driver.values.resources.csiProvisioner.limits.memory=2Gi \\
    --config csiDriverConfigs.azuresan-csi-driver.values.resources.csiResizer.limits.memory=4Gi
""")
                    ]
                }
            ]
        }
        ap.Stage {
            stage = "provision_disk"
            displayName = "Provision disks"
            dependsOn = ["create_cluster"]
            condition = "and(in(dependencies.create_cluster.result, 'Succeeded', 'SucceededWithIssues', 'Skipped'), \${{ parameters.run_provision_disk }})"
            jobs = [
                job.Job {
                    job = "provision"
                    displayName = "Provision disks and bind PV/PVCs"
                    # 48 hours. Volume writes are paced at 3,000 per hour, so
                    # 40,000 volumes alone take about 14 hours.
                    timeoutInMinutes = 2880
                    steps = prepareCluster + [
                        steps.Bash {
                            displayName = "Install Python dependencies"
                            bash = """
python3 -m pip install --disable-pip-version-check --target "$(Agent.TempDirectory)/python-deps" \\
    --requirement "$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/py/requirements.txt"
"""
                        }
                        common.RecordCurrentTime("PROVISION_START_TIME")
                        azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Provision Elastic SAN volumes", script = """
PYTHONPATH="$(Agent.TempDirectory)/python-deps" python3 "$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/py/provision.py" \\
    --cluster-id "$(CLUSTER_ID)" \\
    --disk-total "$(DISK_TOTAL)" \\
    --disk-target-total \${{ parameters.disk_target_total }}
""")
                        # Also the time provisioning ended.
                        common.RecordCurrentTime("BIND_START_TIME")
                        azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Bind PV/PVCs", script = """
# Written by provision.py; its volumes_file_line describes the columns.
volumes_file="$(Agent.TempDirectory)/volumes.tsv"
if [[ ! -s "$volumes_file" ]]; then
    echo "No new volumes to bind"
    exit 0
fi

# One trace line per command would bury the log under the per-volume loop.
set +x
manifests="$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/manifests"
# One file per namespace: a volume group's Namespace and up to 100 PV/PVC pairs.
rendered="$(Agent.TempDirectory)/rendered"
mkdir "$rendered"
# Selects exactly the claims this run adds.
export generation="i$(DISK_TOTAL)-to-\${{ parameters.disk_target_total }}"
export index namespace name_suffix san_name volume_handle target_iqn target_portal
while IFS=$'\\t' read -r index namespace name_suffix san_name volume_handle target_iqn target_portal; do
    # The namespace goes first in its file, so one apply creates it before the
    # claims in it.
    if [[ ! -e "$rendered/$namespace.yaml" ]]; then
        kubectl create namespace "$namespace" --dry-run=client --output yaml > "$rendered/$namespace.yaml"
    fi
    envsubst < "$manifests/pv-pvc.yaml" >> "$rendered/$namespace.yaml"
done < "$volumes_file"

set -x
# Four files at a time, one kubectl per file. kubectl prints one line per
# object; its errors still reach the log.
find "$rendered" -name '*.yaml' -print0 \\
    | xargs --null --max-args 1 --max-procs 4 kubectl apply --server-side --force-conflicts --field-manager telescope-esan-static --filename \\
    > /dev/null
kubectl wait persistentvolumeclaims --all-namespaces --selector "telescope-disk-generation=$generation" --for=jsonpath='{.status.phase}'=Bound --timeout=1h
""")
                        common.RecordCurrentTime("BIND_END_TIME")
                        recordScaleState("\${{ parameters.disk_target_total }}", "$(ATTACHED_TOTAL)")
                    ]
                }
            ]
        }
        ap.Stage {
            stage = "attach_pod"
            displayName = "Attach Pods"
            dependsOn = ["create_cluster", "provision_disk"]
            condition = "and(in(dependencies.create_cluster.result, 'Succeeded', 'SucceededWithIssues', 'Skipped'), in(dependencies.provision_disk.result, 'Succeeded', 'SucceededWithIssues', 'Skipped'), \${{ parameters.run_attach_pod }})"
            jobs = [
                job.Job {
                    job = "attach"
                    displayName = "Create Deployments and wait for Pod Ready"
                    timeoutInMinutes = 2880
                    steps = prepareCluster + [
                        common.RecordCurrentTime("ATTACH_START_TIME")
                        azure.AzCli(const.DEFAULT_SERVICE_CONNECTION, "Create Deployments and wait for Pod Ready", script = """
attach_target_total=\${{ parameters.attach_target_total }}
if (( attach_target_total < $(ATTACHED_TOTAL) || attach_target_total > $(DISK_TOTAL) )); then
    echo "FAILED ELASTIC SAN SCALE CHECK: attach target total $attach_target_total must be between attachedTotal $(ATTACHED_TOTAL) and diskTotal $(DISK_TOTAL)" >&2
    exit 1
fi
if (( attach_target_total == $(ATTACHED_TOTAL) )); then
    echo "No new Pods to attach"
    exit 0
fi

# One trace line per command would bury the log under the per-volume loop.
set +x
manifests="$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/manifests"
# One file per namespace: up to 100 Deployments.
rendered="$(Agent.TempDirectory)/rendered"
mkdir "$rendered"
# Selects exactly the Deployments this run adds.
export generation="i$(ATTACHED_TOTAL)-to-$attach_target_total"
export index namespace name_suffix BUSYBOX_IMAGE="${const.BUSYBOX_IMAGE}"
# One Deployment per volume index in [attachedTotal, attach_target_total).
for (( index = $(ATTACHED_TOTAL); index < attach_target_total; index++ )); do
    # The names provision.py gave the claim: 20,000 volumes per SAN, 100 per
    # volume group.
    printf -v name_suffix 's%03d-vg%03d-v%04d' $(( index / 20000 )) $(( index % 20000 / 100 )) $(( index % 100 ))
    namespace="telescope-esan-\${name_suffix%-v*}"
    envsubst < "$manifests/deployment.yaml" >> "$rendered/$namespace.yaml"
done

set -x
# Four files at a time, one kubectl per file. kubectl prints one line per
# object; its errors still reach the log.
find "$rendered" -name '*.yaml' -print0 \\
    | xargs --null --max-args 1 --max-procs 4 kubectl apply --server-side --force-conflicts --field-manager telescope-esan-static --filename \\
    > /dev/null
# A Deployment is Available once its Pod is Ready. Its Pod may not exist yet
# right after the apply, so wait on the Deployments.
kubectl wait deployments --all-namespaces --selector "telescope-attach-generation=$generation" --for=condition=Available --timeout=2h
""")
                        common.RecordCurrentTime("ATTACH_END_TIME")
                        recordScaleState("$(DISK_TOTAL)", "\${{ parameters.attach_target_total }}")
                    ]
                }
            ]
        }
        ap.Stage {
            stage = "cleanup_resource_group"
            displayName = "Delete AKS resource group"
            dependsOn = ["create_cluster", "provision_disk", "attach_pod"]
            condition = "and(always(), \${{ parameters.run_cleanup_resource_group }})"
            jobs = [
                job.Job {
                    job = "cleanup"
                    displayName = "Delete resource group"
                    timeoutInMinutes = 2880
                    steps = [
                        resolveCluster
                        azure.DeleteResourceGroup(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "$(CLUSTER_RESOURCE_GROUP)",
                            "$(CLUSTER_SUBSCRIPTION)",
                            # Not the default always(): without a resolved
                            # resource group there is nothing to delete.
                            condition = "succeeded()")
                    ]
                }
            ]
        }
    ]
}
