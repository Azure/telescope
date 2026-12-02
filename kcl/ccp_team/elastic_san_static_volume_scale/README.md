# Elastic SAN static volume scale

Provisions 1,500 Azure Elastic SAN volumes on one AKS cluster and attaches each to a Pod,
staying under the Azure Resource Manager (ARM) throttles, in two jobs:

1. **Provision volumes** creates the Elastic SAN volumes for the new index range, recreates any
   that fail, creates one static PV/PVC pair per volume, and waits for every new PVC to be Bound.
2. **Attach Pods** creates one Deployment per PVC and waits for every new Pod to be Ready.

Azure DevOps reports the duration of each job. The cluster is an existing one (`cluster_id`)
or one that the optional **Create AKS cluster** job creates first (`create_cluster`).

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
| [pipeline.k](./pipeline.k) | Pipeline definition: parameters, jobs, and the Bash script of every `az` and `kubectl` step |
| [job_steps.k](./job_steps.k) | Shared by the jobs: resolve the cluster, read the scale state, record the scale state, apply manifest files |
| [manifests/](./manifests) | `envsubst` templates for the PV/PVC pair and the Deployment of one volume |
| [py/provision.py](./py/provision.py) | Creates the SANs, volume groups and volumes with the Azure SDK under the rate limits, and repairs the volumes that fail |
| [py/test_provision.py](./py/test_provision.py) | Tests for provision.py against an in-memory ARM |
| [py/requirements.txt](./py/requirements.txt) | Python dependencies of provision.py |

Only the volume creation is Python: it sends tens of thousands of concurrent ARM calls that
have to be retried and kept under two throttles. Everything else is Bash.

[pipeline.yaml](./pipeline.yaml) is generated from the two `.k` files. Run both commands from the
repository root; the tests need the packages in [py/requirements.txt](./py/requirements.txt):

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

With `create_cluster` set, the first job creates a cluster that meets these requirements, and
the later jobs use it instead of `cluster_id`:

- resource group and cluster `esan-static-<build ID>` in `southeastasia`, in the default
  Telescope subscription, the only one whose storage write rate limit has been raised;
- virtual network `aks-vnet` with the subnet `nodes`, which has the `Microsoft.Storage`
  service endpoint;
- Microsoft Entra ID authentication with Azure RBAC and no local accounts, which the
  subscription requires;
- a system node pool of 2 `Standard_D8ds_v6` nodes with the taint
  `CriticalAddonsOnly=true:NoSchedule`, so the attach Pods never run on it;
- the user node pool `workload` for the attach Pods: 10 `Standard_D8ds_v6` nodes, sized in
  [Scale](#scale);
- Azure Container Storage with Elastic SAN, with the memory limits of the CSI sidecars raised.

The **Resolve AKS cluster** step of every job logs the cluster's resource ID. To keep working on
the cluster in a later run, pass that ID as `cluster_id` and leave `create_cluster` unset.

## Scale

The number of volumes and of attached Pods is `TARGET_TOTAL` in [pipeline.k](./pipeline.k),
1,500: the `workload` node pool has 10 nodes, with 150 attach Pods on each. The pool is that
small to use little of the subscription's quota. For a larger run, change the node count and
`TARGET_TOTAL` in a pull request.

## Scale state

The ConfigMap `kube-system/telescope-esan-static-scale` stores `volumeTotal` and
`attachedTotal`, with `attachedTotal <= volumeTotal`. A cluster without the ConfigMap starts at
zero. Each job handles only the indexes its total has not reached:

```text
Provision volumes: [volumeTotal, TARGET_TOTAL)
Attach Pods:       [attachedTotal, TARGET_TOTAL)
```

A total advances only after its job fully succeeds: `volumeTotal` after every new PVC is Bound,
`attachedTotal` after every new Pod is Ready. A failed run can be queued again; volumes that
already exist and are Succeeded are kept, and Kubernetes objects are re-applied with server-side
apply. A run on a cluster that has reached `TARGET_TOTAL` changes nothing, and after
`TARGET_TOTAL` is raised a run adds only the difference.

## Deterministic resources

The geometry is fixed at 200 volume groups of 100 volumes, so each SAN holds 20,000 volumes. The
global index alone determines the SAN, volume group and volume names (`plan_volumes` in
[provision.py](./py/provision.py)) and the namespace, PV and PVC names (`volumes_file_line`
there). The Attach Pods job derives the same Kubernetes names from the index in
[pipeline.k](./pipeline.k), so the geometry must not change while clusters provisioned with it
still exist.

A SAN or volume group in the range that does not exist yet is created; a range that crosses a
multiple of 20,000 starts the next SAN. One that already exists
is used as it is; its settings are not compared with what the pipeline would create.

## ARM rate limits

[provision.py](./py/provision.py) calls ARM through the Azure SDK
(`azure-mgmt-elasticsan`). Its `RateLimitPolicy`, a per-retry policy of the SDK client, makes
every Elastic SAN write and List call wait for a slot of a
[pyrate-limiter](https://github.com/vutran1710/PyrateLimiter) `Limiter`:

| Rates | Pacing | Azure limit it stays under |
|---|---|---|
| `WRITE_RATES` | 3,000 per 3,610 s, and 10 per second | about 3,600 writes per hour per subscription |
| `LIST_RATES` | 90 per 300 s | about 100 List calls per 5 minutes |

The SDK retries throttled or failed calls, honoring `Retry-After`; each retry of a write or a
List takes a new limiter slot. At 3,000 writes per hour, 1,500 volumes take about half an hour and
40,000 would take about 14 hours.

## Queue parameters

| Parameter | Behavior |
|---|---|
| `create_cluster` | Create the AKS cluster first and use it; `cluster_id` is ignored |
| `cluster_id` | ARM resource ID of the existing AKS cluster; required unless `create_cluster` is set |
| `run_cleanup_resource_group` | Delete the AKS resource group after the other jobs finish |

## Provision volumes

The job first gets cluster credentials and converts the kubeconfig with `kubelogin`, so `kubectl`
logs in to a Microsoft Entra ID cluster as the pipeline's service connection. It then handles only
the new index range:

1. **Read scale state** reads the ConfigMap and passes the totals to the Bash steps as job
   variables.
2. **Provision Elastic SAN volumes** runs [provision.py](./py/provision.py), which
   1. reads `volumeTotal` from the ConfigMap with `kubectl`, as the first index of the range;
   2. creates the SANs and volume groups of the range that do not exist yet;
   3. lists the volumes of those volume groups to see what already exists;
   4. for up to five rounds, deletes Failed volumes, creates the ones not found, and waits for them to
      settle;
   5. writes one line per volume (names and iSCSI target) to a file for the next step.
3. **Bind PV/PVCs** writes one manifest file per namespace from that file, applies them four at
   a time, and waits up to an hour for every new PVC to be Bound.
4. **Record scale state** advances `volumeTotal`.

If volumes are still not Succeeded after the five rounds, the step fails and logs one
`[unfinished] <resource group>/<SAN>/<volume group>/<volume> state=<state>` line per volume.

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
that is not an AKS resource ID, a ConfigMap without both totals, and a `TARGET_TOTAL` outside
`[attachedTotal, volumeTotal]` in the Attach Pods job. A wait that times out fails with `kubectl wait`'s own
`timed out waiting for the condition` lines, one per object.

## Resource-group cleanup

`run_cleanup_resource_group` defaults to `false`. When set, the cleanup job runs even if an
earlier job failed and deletes the cluster's resource group, which removes the AKS cluster,
its node resource group with the Elastic SANs, and the virtual network of a cluster created by
`create_cluster`. Use it only for disposable benchmark clusters.
