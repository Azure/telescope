# Hyperscale API server executing seats

H8 provisions 12 CL2 runner nodes and 22,000 KWOK nodes, with 300 advertised
pod slots per KWOK node. KWOK retains 100 nodes per controller and pod-stage
parallelism 150.
The real KWOK controller pool has 74 nodes to host all 220 controllers.

The initial indexed CL2 Job runs eight drivers in `clusterloader2`. A second
indexed Job runs four drivers in `clusterloader2-second`, with no configured delay
after the first Job's Kubernetes `status.startTime` is available. Both waves use the same
runner pool, with 6 CPU and 32 GiB requested per driver.

The initial H8 wave uses `cl2-deployments.yaml`, a creation-only scenario sized
for 18,000 workload nodes at 50 pods/node per driver. Each driver creates 5,000
single-Pod Deployments in each of 180 namespaces: 900,000 Deployments per driver,
or 7,200,000 total. A global QPS tuning set per driver paces logical creation at
500/s (4,000/s combined), with burst 100, for a nominal 30-minute schedule.
This direct object count does not subtract the old scenario's Job reservations.
Both H8 waves disable the exec service. There are no Deployment startup/wait
measurements, scaling phases, DaemonSets, or scheduler-throughput modules in the
creation-only first wave; external deletion would invalidate those measurements.
H2/H4 retain their existing Deployment scenario and throughput.

The pipeline runs [cleanup_running_deployments.py](../../../scripts/cleanup_running_deployments.py)
on the pipeline agent alongside the H8 Jobs, using the existing kubeconfig and
installed Python Kubernetes client. It LIST/WATCHes Running Pods with this
run's `telescope-run=$(RUN_ID),group=load` labels. Before deleting, it re-reads the
Pod and follows its controller ownership through ReplicaSet to Deployment,
verifying labels and UIDs at each level. Only single-replica Deployments are
eligible; Pod phase Running is sufficient, not readiness or availability.
Deployment DELETE uses background propagation and UID/resourceVersion
preconditions. It never directly deletes workload namespaces, ReplicaSets, or Pods.

Cleanup is best-effort: 64 workers, a bounded 4,096-item queue, and a shared
4,000 Deployment DELETE-attempts/s ceiling, including retries. API reads and
cascading controller writes are additional traffic. Retries are bounded per
queued candidate; periodic paginated relists revisit skipped/failed candidates.
Errors, queue overflows, unsupported replica counts, and accepted-delete totals
are logged. Accepted deletion does not mean dependants have disappeared.
Cleanup access failures stop the helper and emit pipeline warnings; creation
continues. The helper is stopped when the CL2 runner exits, including failures.

The 7.2-million cumulative Pod target exceeds the 6.6-million advertised slots
if cleanup falls behind. This experiment intentionally relies on best-effort
cleanup, not a hard retained-object bound: it does not stop or slow creation on
backlog, and can still exceed scheduling capacity or the main-etcd quota.
Deletion also creates revisions; compaction and garbage collection must keep
up for storage to be reclaimed. Increasing QPS or adding cleanup does not
increase the 8-GiB etcd quota.

The second wave uses the separate `cl2-secrets.yaml` manifest. It creates only
Opaque Secrets with a fixed 128-byte synthetic payload, with no Deployment,
Pod, or reconciliation/measurement modules from the initial wave. Each driver
creates 15,300 Secrets in each of 100 namespaces: 1,530,000 Secrets per driver,
or 6,120,000 across all four drivers. The Secret count is independent of node
count. A dedicated global QPS tuning set paces creation at 850 operations/second
per driver (3,400 combined), with burst 100. This gives a nominal 30-minute
creation schedule, not a hard runtime limit or a guarantee of successful writes.
Neither wave's pacing caps HTTP retries.

The H8 creation-only Jobs set `--enable-exec-service=false`; they do not need
CL2's exec service. The default exec service creates and deletes the shared
`cluster-loader` namespace, which can cause collisions and stuck namespace
termination across drivers.

The Secret creation step is named so CL2 logs/reports its execution time.
Seats, Secret CREATE response rates, and Secret-shard storage usage should be
measured over this phase. There is no Secret deletion phase or automatic workload
namespace deletion in the second wave; Secrets remain until explicit cleanup or
cluster deletion. Even with a small payload, metadata, encryption, and etcd
overhead can exhaust the Secret shard. This workload does not bound live storage.

Each wave has separate configuration and RBAC bindings. CL2 generates a random
workload namespace prefix per driver; stale namespace deletion is disabled so
one driver does not remove another driver's workload.

The second wave still launches if the first Job has already failed.
The runner waits for both Jobs and reports failure if either fails. Automatic
cluster cleanup cannot begin while either wave is still being monitored.
`keep_cluster=true` retains the cluster after the run.

H2 and H4 continue to run a single CL2 Job.
