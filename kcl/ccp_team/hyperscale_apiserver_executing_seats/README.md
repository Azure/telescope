# CL2 driver completion

This experiment branches from run **88745**, commit
`98b02295fa8566de1072c6be9fe8bc547bf9e07a`. Its workload settings are
unchanged apart from the region: H8 launches a single wave of eight drivers at 800 pods/s per
driver, on eight `Standard_D16dS_v4` runners, requesting 6 CPUs and 32Gi per
driver. The pipeline now uses Southeast Asia instead of Sweden Central
for all tiers. It retains 18,000 H8 KWOK nodes, the original
`NODES: 12000` override, 25 pods/node, QPS 350, burst 100, the original image/arguments, and no
per-Deployment ConfigMap or Secret bundles. Other H2/H4 settings are unchanged.
The uppercase `NODES` override is not a verified workload cap: the template
uses `.Nodes`, and the driver has no explicit `--nodes` argument.

The CL2 Job is now Indexed, with `restartPolicy: Never` and
`backoffLimitPerIndex: 0`. A failed driver fails its index without a retry;
other running and pending indexes continue. Neither `maxFailedIndexes`
nor a global `backoffLimit` is set: the per-index setting makes the latter
default to MaxInt32 instead of imposing a fail-fast limit.

After every required index finishes, any failed index makes the overall
Job fail; only all-success completes successfully. The pipeline runner
waits for the named Job's `Failed` or `Complete` condition, not pod counts
(which can be empty or incomplete while drivers are still being created).
`FailureTarget` alone is not terminal and does not end monitoring. Apply
errors and the existing 20-consecutive-API-error cutoff still fail the step.
This does not diagnose or hide the original driver's exit.

These are Kubernetes controller semantics, not locally simulated guarantees:
[backoff limit per index](https://kubernetes.io/docs/concepts/workloads/controllers/job/#backoff-limit-per-index)
is stable since Kubernetes 1.33 and supported by this pipeline's unchanged
1.36 target. Controller behavior must still be verified in a real run.
