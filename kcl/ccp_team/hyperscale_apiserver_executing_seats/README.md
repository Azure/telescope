# Hyperscale API server executing seats

H8 provisions 12 CL2 runner nodes and 22,000 KWOK nodes, with 300 advertised
pod slots per KWOK node. KWOK retains 100 nodes per controller and pod-stage
parallelism 150.
The real KWOK controller pool has 74 nodes to host all 220 controllers.

The indexed CL2 Job runs eight drivers in `clusterloader2`, with 6 CPU and
32 GiB requested per driver. H8 also runs kperf directly on the ADO agent,
concurrently after CL2 Job submission, with no configured delay. There is no
second CL2 Job. The runner pool remains unchanged from run 89403.

The initial wave explicitly sizes its workload for 18,000 nodes at 28 pods/node,
not the provisioned 22,000. Each driver targets 503,460 initial load Deployments at
400 pods/second, with a randomized creation scheduling window of 1,260 seconds.
The eight drivers target 4,027,680 initial load Deployments in total.
Scaling and deletion timings also derive from this throughput.
The 6.6 million advertised pod slots also leave room for CL2's
DaemonSet and scheduler-throughput workloads. Pod capacity does not guarantee
enough main-etcd space for the larger Deployment and ReplicaSet workload.

The `kperf-secrets.yaml` load profile schedules Opaque Secret CREATEs at
4,000 attempts/second for 3,600 seconds, with a 128-byte payload, 100 connections,
4,000 request workers and `maxRetries: 0`. Failed requests are recorded, not
retried; 4,000 successful writes/second is not guaranteed. Unlike
`runkperf data secret add`, this runner continuously schedules requests without
waiting for a whole batch to finish.

The pipeline installs the binaries from
`ghcr.io/liyu-ma/kperf:secret-ingestion-20261208`, pinned by digest in `pipeline.k`.
The image is published and anonymously readable. The stock 0.3.7 timed runner
does not support Secret POST bodies.

```bash
kperf runner run \
  --kubeconfig "$HOME/.kube/config" \
  --config kcl/ccp_team/hyperscale_apiserver_executing_seats/kperf-secrets.yaml \
  --max-retries 0 \
  --result kperf-secrets-result.json
```

The `kperf-secrets` namespace is prepared before CL2 starts. kperf uses the
ADO service connection's existing kubeconfig, not a new Kubernetes service
account, and does not create CL2's shared exec-service namespace. The Deployment
wave's exec service is unchanged.

The one-hour duration controls scheduling; in-flight requests can take longer
to finish. Up to 14.4 million Secrets can be retained, and the Secret shard can
exhaust its quota. No Secret data is automatically deleted. Results are
published as the `kperf-secrets` pipeline artifact; request errors are recorded
there even if the runner process exits successfully. Use the
`telescope-kperf-secrets/<build ID>` user agent for audit attribution.

The runner waits for both workloads and reports process failures from either.
Automatic cluster cleanup cannot begin while either workload is running.
`keep_cluster=true` retains the cluster after the run.

H2 and H4 continue to run a single CL2 Job.
