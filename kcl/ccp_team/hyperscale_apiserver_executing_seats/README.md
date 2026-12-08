# Hyperscale API server executing seats

H8 provisions 12 CL2 runner nodes and 22,000 KWOK nodes, with 300 advertised
pod slots per KWOK node. KWOK retains 100 nodes per controller and pod-stage
parallelism 150.
The real KWOK controller pool has 74 nodes to host all 220 controllers.

The initial indexed CL2 Job runs eight drivers in `clusterloader2`. A second
indexed Job runs four drivers in `clusterloader2-second`, scheduled 30 minutes
after the first Job's Kubernetes `status.startTime`. Both waves use the same
runner pool, with 6 CPU and 32 GiB requested per driver.

The initial wave explicitly sizes its workload for 18,000 nodes at 25 pods/node,
not the provisioned 22,000. Each driver targets 449,460 initial load Deployments at
400 pods/second, with a randomized creation scheduling window of 1,125 seconds.
The eight drivers target 3,595,680 initial load Deployments in total.
Scaling and deletion timings also derive from this throughput.
The 6.6 million advertised pod slots also leave room for CL2's
DaemonSet and scheduler-throughput workloads. Pod capacity does not guarantee
enough main-etcd space for the larger Deployment and ReplicaSet workload.

The second wave uses the separate `cl2-secrets.yaml` manifest. It creates only
Opaque Secrets with a fixed 128-byte synthetic payload, with no Deployment,
Pod, or reconciliation/measurement modules from the initial wave. Each driver
creates 10,800 Secrets in each of 100 namespaces: 1,080,000 Secrets per driver,
or 4,320,000 across all four drivers. The Secret count is independent of node
count. A dedicated global QPS tuning set paces creation at 750 operations/second
per driver (3,000 combined), with burst 100. This gives a nominal 24-minute
creation schedule, not a hard runtime limit or a guarantee of successful writes.
Neither wave's pacing caps HTTP retries.

The Secret-only Job sets `--enable-exec-service=false`; its creation-only phase
does not need CL2's exec service. The default exec service creates and deletes
the shared `cluster-loader` namespace, which can cause collisions and stuck
namespace termination across drivers. The Deployment wave's exec service
configuration is unchanged.

Each Secret driver index permits up to 10 retries after its initial failed
attempt, using replacement Pods with Kubernetes Job backoff. Successful indexes
are not rerun. `restartPolicy: Never` preserves each attempt's logs in its own
Pod. Every retry starts CL2 afresh with new workload namespaces; it does not
resume the previous attempt. Previously created namespaces and Secrets remain,
so retries can increase storage beyond the initial target. Deployment drivers
retain their no-retry policy.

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
