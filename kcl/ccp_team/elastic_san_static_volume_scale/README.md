# Elastic SAN static volume scale

Grows the number of Azure Elastic SAN volumes on one AKS cluster to a target total, staying
under the Azure Resource Manager (ARM) throttles, in two independently runnable stages:

1. **Provision volumes** creates the Elastic SAN volumes for the new index range, recreates any
   that fail, creates one static PV/PVC pair per volume, and waits for every new PVC to be Bound.
2. **Attach Pods** creates one Deployment per PVC and waits for every new Pod to be Ready.

Azure DevOps reports the duration of each stage. The cluster is an existing one (`cluster_id`)
or one that the optional **Create AKS cluster** stage creates first (`create_cluster`).

## Static provisioning

The volumes are statically provisioned: the pipeline creates each Elastic SAN volume itself
through ARM, then creates a PersistentVolume that points at it and a PersistentVolumeClaim
that names that PersistentVolume ([manifests/pv-pvc.yaml](./manifests/pv-pvc.yaml)). Both have an
empty `storageClassName`, so no StorageClass is involved and the CSI driver's provisioner never
creates a volume. The driver (`san.csi.azure.com`) only attaches and mounts the volumes for the
Pods.

With dynamic provisioning, the driver would create the volumes from the PVCs, at its own pace
and with its own retries. Creating them in the pipeline keeps the ARM calls under the
subscription's write limit and makes every name a function of the volume's index, so a run can
be retried or continued.

The PersistentVolumes have the reclaim policy `Retain`: deleting a PVC or PV leaves the Elastic
SAN volume in place.

## Layout

| File | Purpose |
|---|---|
| [pipeline.k](./pipeline.k) | Pipeline definition: parameters, stages, and the Bash script of every `az` and `kubectl` step |
| [job_steps.k](./job_steps.k) | Shared by the jobs: resolve the cluster, read the scale state, record the scale state, apply manifest files |
| [manifests/](./manifests) | `envsubst` templates for the PV/PVC pair and the Deployment of one volume |
| [py/provision.py](./py/provision.py) | Decides which SANs, volume groups and volumes to create, and repairs the volumes that fail |
| [py/arm_client.py](./py/arm_client.py) | ARM client: rate limiters and retries |
| [py/test_provision.py](./py/test_provision.py) | Tests for both Python files against an in-memory ARM |
| [py/requirements.txt](./py/requirements.txt) | Python dependency of the two files |

Only the volume creation is Python: it sends tens of thousands of concurrent ARM calls that
have to be retried and kept under two throttles. Everything else is Bash.

[pipeline.yaml](./pipeline.yaml) is generated from the two `.k` files. Run both commands from the
repository root; the tests need `aiohttp`:

```bash
kcl run kcl/ccp_team/elastic_san_static_volume_scale -S output -o kcl/ccp_team/elastic_san_static_volume_scale/pipeline.yaml
```

```bash
python3 -m unittest discover --start-directory kcl/ccp_team/elastic_san_static_volume_scale/py
```

## Cluster requirements

- Node pools on the cluster's own subnet (`az aks create --vnet-subnet-id`), with the Storage
  service endpoint enabled on that subnet. A volume group admits only the subnets named in its
  rules, so Provision volumes fails on a cluster that uses an AKS-managed virtual network.
- Azure Container Storage with the Elastic SAN CSI driver (`san.csi.azure.com`), which attaches
  the volumes to the Pods.
- The role Azure Container Storage Operator for the cluster's kubelet identity on the node
  resource group, where the SANs are.

## Create AKS cluster

With `create_cluster` set, the first stage creates a cluster that meets these requirements, and
the later stages use it instead of `cluster_id`:

- resource group and cluster `esan-static-<build ID>` in `southeastasia`, in the default
  Telescope subscription, the only one whose storage write rate limit has been raised;
- virtual network `aks-vnet` with the subnet `nodes`, which has the `Microsoft.Storage`
  service endpoint;
- Microsoft Entra ID authentication with Azure RBAC and no local accounts, which the
  subscription requires;
- a system node pool of 2 `Standard_D8ds_v6` nodes with the taint
  `CriticalAddonsOnly=true:NoSchedule`, so the attach Pods never run on it;
- the user node pool `workload` for the attach Pods: 10 `Standard_D8ds_v6` nodes of 250 Pods
  each, enough for 2,500 attached Pods. The count is fixed to use little of the subscription's
  quota; change it in a pull request if a run needs more;
- Azure Container Storage with Elastic SAN, with the memory limits of the CSI sidecars raised.

The **Resolve AKS cluster** step of every job logs the cluster's resource ID. To keep working on
the cluster in a later run, pass that ID as `cluster_id` and leave `create_cluster` unset.

## Scale state

The ConfigMap `kube-system/telescope-esan-static-scale` stores `volumeTotal` and
`attachedTotal`, with `attachedTotal <= volumeTotal`. A cluster without the ConfigMap starts at
zero. Targets only move forward:

```text
Provision volumes: [volumeTotal, volume_target_total)
Attach Pods:       [attachedTotal, attach_target_total)
```

A total advances only after its stage fully succeeds: `volumeTotal` after every new PVC is Bound,
`attachedTotal` after every new Pod is Ready. A failed run can be retried with the same target;
volumes that already exist and are Succeeded are kept, and Kubernetes objects are re-applied with
server-side apply.

## Deterministic resources

The geometry is fixed at 200 volume groups of 100 volumes, so each SAN holds 20,000 volumes. The
global index alone determines the SAN, volume group and volume names (`plan_volumes` in
[provision.py](./py/provision.py)) and the namespace, PV and PVC names (`volumes_file_line`
there). The Attach Pods stage derives the same Kubernetes names from the index in
[pipeline.k](./pipeline.k), so the geometry must not change while clusters provisioned with it
still exist.

A SAN or volume group in the range that does not exist yet is created; a range that crosses a
multiple of 20,000 starts the next SAN. One that already exists
is used as it is; its settings are not compared with what the pipeline would create.

## ARM rate limits

Every ARM write and List call goes through a limiter in [arm_client.py](./py/arm_client.py):

| Limiter | Pacing | Azure limit it stays under |
|---|---|---|
| `WRITE_WINDOWS` | 3,000 per 3,610 s, and 10 per second | about 3,600 writes per hour per subscription |
| `LIST_WINDOWS` | 90 per 300 s | about 100 List calls per 5 minutes |

Throttled or failed calls are retried, honoring `Retry-After`; each retry of a write or a List
takes a new limiter slot. At 3,000 writes per hour, 40,000 volumes take about 14 hours.

## Queue parameters

| Parameter | Behavior |
|---|---|
| `create_cluster` | Create the AKS cluster first and use it; `cluster_id` is ignored |
| `cluster_id` | ARM resource ID of the existing AKS cluster; required unless `create_cluster` is set |
| `run_provision_volume` | Run the Provision volumes stage |
| `volume_target_total` | Desired total of Bound volumes; 100 by default |
| `run_attach_pod` | Run the Attach Pods stage |
| `attach_target_total` | Desired total of attached Pods; 100 by default, cannot exceed `volumeTotal` |
| `run_cleanup_resource_group` | Delete the AKS resource group after the selected stages finish |

Example: provision and bind 40,000 volumes, then attach 10,000 Pods. A later run can raise
`attach_target_total` without rerunning Provision volumes.

```text
cluster_id: /subscriptions/.../resourceGroups/.../providers/Microsoft.ContainerService/managedClusters/...
run_provision_volume: true
volume_target_total: 40000
run_attach_pod: true
attach_target_total: 10000
run_cleanup_resource_group: false
```

## Provision volumes

The job first gets cluster credentials and converts the kubeconfig with `kubelogin`, so `kubectl`
logs in to a Microsoft Entra ID cluster as the pipeline's service connection. It then handles only
the new index range:

1. **Read scale state** reads the ConfigMap and passes the totals to the later steps as job
   variables.
2. **Provision Elastic SAN volumes** runs [provision.py](./py/provision.py), which
   1. creates the SANs and volume groups of the range that do not exist yet;
   2. lists the volumes of those volume groups to see what already exists;
   3. for up to five rounds, deletes Failed volumes, creates the ones not found, and waits for them to
      settle;
   4. writes one line per volume (names and iSCSI target) to a file for the next step.
3. **Bind PV/PVCs** writes one manifest file per namespace from that file, applies them four at
   a time, and waits up to an hour for every new PVC to be Bound.
4. **Record scale state** advances `volumeTotal`.

If volumes are still not Succeeded after the five rounds, the step fails and logs one
`[unfinished] <volume ID> state=<state>` line per volume.

The job log has `PROVISION_START_TIME`, `BIND_START_TIME` (also the time provisioning ended)
and `BIND_END_TIME`; the attach job has `ATTACH_START_TIME` and `ATTACH_END_TIME`.

Volumes are 1 GiB in availability zone 2. A new SAN has 3 TiB base plus 17 TiB extended capacity.
Base capacity costs more because it sets the SAN's IOPS and throughput; 3 TiB leaves headroom for
concurrent attach and mount operations, and extended capacity supplies the rest.

## Attach Pods

The **Create Deployments and wait for Pod Ready** step derives Deployment and PVC names from the
index range, writes one manifest file per namespace, applies them four at a time, and waits up to
two hours for the Pods to be Ready. **Record scale state** then advances `attachedTotal`. Each
Deployment has one replica and uses `Recreate`, so a rollout never runs two Pods on the same
ReadWriteOnce volume. The Pod only holds the mount: it requests `10m` CPU and `20Mi` memory and
has no node selector or topology constraint.

## Failure messages

The pipeline's own checks fail with `FAILED ELASTIC SAN SCALE CHECK: <reason>`: a `cluster_id`
that is not an AKS resource ID, a ConfigMap without both totals, and an attach target outside
`[attachedTotal, volumeTotal]`. A wait that times out fails with `kubectl wait`'s own
`timed out waiting for the condition` lines, one per object.

## Resource-group cleanup

`run_cleanup_resource_group` defaults to `false`. When set, the cleanup stage runs even if an
earlier stage failed and deletes the cluster's resource group, which removes the AKS cluster,
its node resource group with the Elastic SANs, and the virtual network of a cluster created by
`create_cluster`. Use it only for disposable benchmark clusters.
