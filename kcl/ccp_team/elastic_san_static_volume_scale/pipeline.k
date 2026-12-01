import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure
import lib.steps.common


# resolveCluster, prepareCluster, recordScaleState and applyManifests are in
# job_steps.k.
output = ap.Pipeline {
    # Runs only when queued by hand: a run creates billable Elastic SAN volumes.
    trigger = "none"
    pr = "none"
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
            name = "run_provision_volume"
            displayName = "Provision volumes and bind PV/PVCs"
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
            name = "volume_target_total"
            displayName = "Desired total Bound Elastic SAN volumes"
            type = "number"
            default = 100
        }
        ap.Parameter {
            name = "attach_target_total"
            displayName = "Desired total attached Deployment Pods"
            type = "number"
            default = 100
        }
    ]
    stages = [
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
                        azure.CreateResourceGroup(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "$(CLUSTER_RESOURCE_GROUP)",
                            "southeastasia",
                            "$(CLUSTER_SUBSCRIPTION)")
                        azure.CreateVNet(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "$(CLUSTER_RESOURCE_GROUP)",
                            "aks-vnet",
                            "10.224.0.0/12",
                            "$(CLUSTER_SUBSCRIPTION)")
                        azure.CreateSubnet(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "$(CLUSTER_RESOURCE_GROUP)",
                            "aks-vnet",
                            "nodes",
                            "10.224.0.0/20",
                            "$(CLUSTER_SUBSCRIPTION)")
                        azure.AzCli(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "Create AKS cluster",
                            """
# --enable-azure-container-storage needs this extension, and so does
# az k8s-extension in the last step of this job.
az extension add \\
    --upgrade \\
    --name k8s-extension

# A volume group admits a subnet only through its Storage service endpoint.
az network vnet subnet update \\
    --ids "$(createSubnet_nodes.NODES_SUBNET_ID)" \\
    --service-endpoints Microsoft.Storage

# The subscription requires clusters to authenticate with Microsoft Entra ID.
# The system pool has two nodes to use little of the subscription's quota. Its
# taint keeps the attach Pods on the workload pool; the Azure Container Storage
# Pods tolerate it.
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
    --node-count 2 \\
    --node-vm-size Standard_D8ds_v6 \\
    --nodepool-taints CriticalAddonsOnly=true:NoSchedule \\
    --enable-azure-container-storage elasticSan
""")
                        # The attach Pods run on this pool. 10 nodes of 250 Pods
                        # hold 2,500 attached Pods and use little of the
                        # subscription's quota. Change the count in a pull
                        # request if a run needs more.
                        azure.CreateNodePool(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "$(CLUSTER_NAME)",
                            "$(CLUSTER_RESOURCE_GROUP)",
                            "$(CLUSTER_SUBSCRIPTION)",
                            azure.NodePool {
                                name = "workload"
                                sku = "Standard_D8ds_v6"
                                count = 10
                                maxPods = 250
                                vnetSubnetId = "$(createSubnet_nodes.NODES_SUBNET_ID)"
                            })
                        azure.AzCli(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "Let the CSI driver use the Elastic SANs",
                            """
# The Elastic SAN CSI driver calls Azure as the kubelet identity, and the SANs
# are in the node resource group.
kubelet_and_node_resource_group=$(az aks show \\
    --name "$(CLUSTER_NAME)" \\
    --resource-group "$(CLUSTER_RESOURCE_GROUP)" \\
    --subscription "$(CLUSTER_SUBSCRIPTION)" \\
    --query "join(' ', [identityProfile.kubeletidentity.objectId, nodeResourceGroup])" \\
    --output tsv)
read -r kubelet_object_id node_resource_group <<< "$kubelet_and_node_resource_group"
az role assignment create \\
    --assignee-object-id "$kubelet_object_id" \\
    --assignee-principal-type ServicePrincipal \\
    --role "Azure Container Storage Operator" \\
    --scope "/subscriptions/$(CLUSTER_SUBSCRIPTION)/resourceGroups/$node_resource_group"
""")
                        azure.AzCli(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "Raise CSI sidecar memory limits",
                            """
# With their default memory limits the CSI sidecars are OOM-killed once the
# cluster has tens of thousands of volumes, and Pods stop attaching. The new
# limits are untuned.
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
            stage = "provision_volume"
            displayName = "Provision volumes"
            dependsOn = ["create_cluster"]
            condition = "and(in(dependencies.create_cluster.result, 'Succeeded', 'SucceededWithIssues', 'Skipped'), \${{ parameters.run_provision_volume }})"
            jobs = [
                job.Job {
                    job = "provision"
                    displayName = "Provision volumes and bind PV/PVCs"
                    # 48 hours instead of the default 60 minutes. Volume writes
                    # are paced at 3,000 per hour, so 40,000 volumes alone take
                    # about 14 hours.
                    timeoutInMinutes = 2880
                    steps = prepareCluster + [
                        steps.Bash {
                            displayName = "Install Python dependencies"
                            bash = """
python3 -m pip install \\
    --disable-pip-version-check \\
    --target "$(Agent.TempDirectory)/python-deps" \\
    --requirement "$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/py/requirements.txt"
"""
                        }
                        common.RecordCurrentTime("PROVISION_START_TIME")
                        azure.AzCli(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "Provision Elastic SAN volumes",
                            """
PYTHONPATH="$(Agent.TempDirectory)/python-deps" python3 "$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/py/provision.py" \\
    --cluster-id "$(CLUSTER_ID)" \\
    --volume-total "$(VOLUME_TOTAL)" \\
    --volume-target-total \${{ parameters.volume_target_total }} \\
    --volumes-file "$(Agent.TempDirectory)/volumes.tsv"
""")
                        # Also the time provisioning ended.
                        common.RecordCurrentTime("BIND_START_TIME")
                        azure.AzCli(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "Bind PV/PVCs",
                            """
# Written by the step above; volumes_file_line in provision.py describes the
# columns.
volumes_file="$(Agent.TempDirectory)/volumes.tsv"
if [[ ! -s "$volumes_file" ]]; then
    echo "No new volumes to bind"
    exit 0
fi

# One trace line per command would bury the log under the per-volume loop.
set +x
# One file per namespace: a volume group's Namespace and up to 100 PV/PVC pairs.
rendered="$(Agent.TempDirectory)/rendered"
mkdir "$rendered"
# Selects exactly the claims this run adds.
export generation="$(VOLUME_TOTAL)-to-\${{ parameters.volume_target_total }}"
export index namespace name_suffix san_name volume_handle target_iqn target_portal
while IFS=$'\\t' read -r index namespace name_suffix san_name volume_handle target_iqn target_portal; do
    # The namespace goes first in its file, so one apply creates it before the
    # claims in it.
    if [[ ! -e "$rendered/$namespace.yaml" ]]; then
        kubectl create namespace "$namespace" \\
            --dry-run=client \\
            --output yaml \\
            > "$rendered/$namespace.yaml"
    fi
    envsubst < "$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/manifests/pv-pvc.yaml" >> "$rendered/$namespace.yaml"
done < "$volumes_file"

set -x
${applyManifests("$rendered")}
# kubectl wait gives up after 30 seconds by default. 100 claims were Bound
# within a minute; an hour is an untuned allowance for 40,000.
kubectl wait persistentvolumeclaims \\
    --all-namespaces \\
    --selector "telescope-volume-generation=$generation" \\
    --for=jsonpath='{.status.phase}'=Bound \\
    --timeout=1h
""")
                        common.RecordCurrentTime("BIND_END_TIME")
                        recordScaleState("\${{ parameters.volume_target_total }}", "$(ATTACHED_TOTAL)")
                    ]
                }
            ]
        }
        ap.Stage {
            stage = "attach_pod"
            displayName = "Attach Pods"
            dependsOn = ["create_cluster", "provision_volume"]
            condition = "and(in(dependencies.create_cluster.result, 'Succeeded', 'SucceededWithIssues', 'Skipped'), in(dependencies.provision_volume.result, 'Succeeded', 'SucceededWithIssues', 'Skipped'), \${{ parameters.run_attach_pod }})"
            jobs = [
                job.Job {
                    job = "attach"
                    displayName = "Create Deployments and wait for Pod Ready"
                    # 48 hours instead of the default 60 minutes, like the
                    # provision job: how long 40,000 Pods take to attach has
                    # not been measured.
                    timeoutInMinutes = 2880
                    steps = prepareCluster + [
                        common.RecordCurrentTime("ATTACH_START_TIME")
                        azure.AzCli(
                            const.DEFAULT_SERVICE_CONNECTION,
                            "Create Deployments and wait for Pod Ready",
                            """
attach_target_total=\${{ parameters.attach_target_total }}
if (( attach_target_total < $(ATTACHED_TOTAL) || attach_target_total > $(VOLUME_TOTAL) )); then
    echo "FAILED ELASTIC SAN SCALE CHECK: attach target total $attach_target_total must be between attachedTotal $(ATTACHED_TOTAL) and volumeTotal $(VOLUME_TOTAL)" >&2
    exit 1
fi
if (( attach_target_total == $(ATTACHED_TOTAL) )); then
    echo "No new Pods to attach"
    exit 0
fi

# One trace line per command would bury the log under the per-volume loop.
set +x
# One file per namespace: up to 100 Deployments.
rendered="$(Agent.TempDirectory)/rendered"
mkdir "$rendered"
# Selects exactly the Deployments this run adds.
export generation="$(ATTACHED_TOTAL)-to-$attach_target_total"
export index namespace name_suffix BUSYBOX_IMAGE="${const.BUSYBOX_IMAGE}"
# One Deployment per volume index in [attachedTotal, attach_target_total).
for (( index = $(ATTACHED_TOTAL); index < attach_target_total; index++ )); do
    # The names provision.py gave the claim: 20,000 volumes per SAN, 100 per
    # volume group.
    printf -v name_suffix 'san-%03d-group-%03d-volume-%04d' $(( index / 20000 )) $(( index % 20000 / 100 )) $(( index % 100 ))
    namespace="telescope-esan-\${name_suffix%-volume-*}"
    envsubst < "$(Build.SourcesDirectory)/kcl/ccp_team/elastic_san_static_volume_scale/manifests/deployment.yaml" >> "$rendered/$namespace.yaml"
done

set -x
${applyManifests("$rendered")}
# A Deployment is Available once its Pod is Ready. Its Pod may not exist yet
# right after the apply, so wait on the Deployments. kubectl wait gives up
# after 30 seconds by default. 10 Pods were Ready in about 20 seconds; two
# hours is an untuned allowance for 40,000.
kubectl wait deployments \\
    --all-namespaces \\
    --selector "telescope-attach-generation=$generation" \\
    --for=condition=Available \\
    --timeout=2h
""")
                        common.RecordCurrentTime("ATTACH_END_TIME")
                        recordScaleState("$(VOLUME_TOTAL)", "\${{ parameters.attach_target_total }}")
                    ]
                }
            ]
        }
        ap.Stage {
            stage = "cleanup_resource_group"
            displayName = "Delete AKS resource group"
            dependsOn = ["create_cluster", "provision_volume", "attach_pod"]
            condition = "and(always(), \${{ parameters.run_cleanup_resource_group }})"
            jobs = [
                job.Job {
                    job = "cleanup"
                    displayName = "Delete resource group"
                    # The same 48 hours as the other jobs: how long a resource
                    # group with 40,000 volumes takes to delete has not been
                    # measured, and the default 60 minutes may not be enough.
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
