# Hyperscale API server executing seats

H8 provisions 12 CL2 runner nodes and 22,000 KWOK nodes, with 300 advertised
pod slots per KWOK node. KWOK retains 100 nodes per controller and pod-stage
parallelism 150.
The real KWOK controller pool has 74 nodes to host all 220 controllers.

The initial indexed CL2 Job runs eight drivers in `clusterloader2`. A second
indexed Job runs four drivers in `clusterloader2-second`, starting 30 minutes
after the first Job's Kubernetes `status.startTime`. Both waves use the same
runner pool, with 6 CPU and 32 GiB requested per driver.

Both waves explicitly size their workload for 18,000 nodes, not the provisioned
22,000. Each driver targets 449,460 initial load Deployments. Initial-wave drivers
target 750 pods/second each; second-wave drivers target 500 pods/second each
(2,000 pods/second combined). The randomized creation scheduling windows are
600 and 900 seconds, respectively. These targets do not cap HTTP retry traffic.
Scaling and deletion timings also derive from each wave's throughput.
The 6.6 million advertised pod slots also leave room for CL2's
DaemonSet and scheduler-throughput workloads.

Each wave has separate configuration and RBAC bindings. CL2 generates a random
workload namespace prefix per driver; stale namespace deletion is disabled so
one driver does not remove another driver's workload.

The second wave still launches if the first Job fails before the delay expires.
The runner waits for both Jobs and reports failure if either fails. Automatic
cluster cleanup cannot begin while either wave is still being monitored.
`keep_cluster=true` retains the cluster after the run.

H2 and H4 continue to run a single CL2 Job.
