# Hyperscale API server executing seats

H8 provisions 8 `Standard_D32d_v4` CL2 runner nodes (32 vCPU / 128 GiB each)
and 22,000 KWOK nodes, with 300 advertised
pod slots per KWOK node. KWOK retains 100 nodes per controller and pod-stage
parallelism 150.
The real KWOK controller pool has 74 nodes to host all 220 controllers.

The indexed CL2 Job runs eight drivers in `clusterloader2`, with 6 CPU and
96 GiB requested per driver, allowing at most one CL2 driver per runner node.
The memory request is not a container memory limit. The pool needs 256 DDv4-family
vCPUs of available quota in Southeast Asia.
H8 also runs kperf in a Kubernetes Job on `kperfpool`,
with 6 CPU and 24 GiB requested, after the CL2 Job's `status.startTime` is
available, with no configured delay. There is no
second CL2 Job. H2/H4 retain their existing CL2 runner sizes and memory requests.
H8 adds one dedicated `Standard_D8ds_v4` node in `kperfpool`, tainted
`kperf=true:NoSchedule`. The kperf Job selects this pool and tolerates its taint;
CL2 drivers remain on `cl2pool`. H2/H4 do not provision the kperf pool.

The initial wave explicitly sizes its workload for 18,000 nodes at 28 pods/node,
not the provisioned 22,000. Each driver targets 503,460 initial load Deployments at
400 pods/second, with a randomized creation scheduling window of 1,260 seconds (21 minutes).
The eight drivers target 4,027,680 initial load Deployments in total.
Scaling and deletion timings also derive from this throughput.
The 6.6 million advertised pod slots also leave room for CL2's
DaemonSet and scheduler-throughput workloads. Pod capacity does not guarantee
enough main-etcd space for the larger Deployment and ReplicaSet workload.

The `kperf-secrets.yaml` load profile schedules Opaque Secret CREATEs at
3,800 attempts/second for 3,600 seconds, with a 128-byte payload, 100 connections,
4,000 request workers and `maxRetries: 0`. Failed requests are recorded, not
retried; 3,800 successful writes/second is not guaranteed. Unlike
`runkperf data secret add`, this runner continuously schedules requests without
waiting for a whole batch to finish.

The Job runs the binary from
`ghcr.io/liyu-ma/kperf:secret-ingestion-20261208`, pinned by digest in `pipeline.k`.
The image is published and anonymously readable. The stock 0.3.7 timed runner
does not support Secret POST bodies.

```bash
kperf runner run \
  --kubeconfig="" \
  --config kcl/ccp_team/hyperscale_apiserver_executing_seats/kperf-secrets.yaml \
  --max-retries 0 \
  --result kperf-secrets-result.json
```

The `kperf-secrets` namespace, service account, RoleBinding and configuration
are prepared before CL2 starts. Its namespace-scoped Role permits only Secret
creation. The Job uses the automatically mounted service-account token through
in-cluster authentication; no ADO credentials are copied into the Pod.
The explicit empty kubeconfig argument prevents the CLI's default file path
from overriding in-cluster authentication.

The `telescope-kperf-secrets` FlowSchema routes only this service account's
Secret CREATEs in `kperf-secrets` to the existing `global-default` APF priority
level, with matching precedence 100. Setup checks that the priority level exists;
it does not create or modify any PriorityLevelConfiguration. Verify the matched
FlowSchema and priority level in telemetry because higher-precedence cluster
policies can override this rule. This is API request priority, not Pod scheduling
priority. The service-account identity also avoids the ADO identity's Azure RBAC
authorization path.

kperf does not create CL2's shared exec-service namespace. The Deployment wave's
exec service is unchanged. The kperf Job has no retries (`backoffLimit: 0`,
`restartPolicy: Never`) and a 3,900-second deadline including startup and drain.

The 60-minute duration controls scheduling; in-flight requests can take longer
to finish. Approximately 13.68 million attempts are scheduled, and retained Secrets can
exhaust its quota. No Secret data is automatically deleted. Results are
published in `runner.log` with Job status as the `kperf-secrets` pipeline artifact;
request errors are recorded
there even if the runner process exits successfully. Use the
`telescope-kperf-secrets/<build ID>` user agent for audit attribution.

The runner waits for both workloads and reports process failures from either.
Automatic cluster cleanup cannot begin while either workload is running.
`keep_cluster=true` retains the cluster after the run.

H2 and H4 continue to run a single CL2 Job.
