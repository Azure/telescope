# Kubernetes object telemetry

Register `kcl/kubernetes_object_telemetry/pipeline.yaml` in Azure DevOps and run
it manually. The pipeline creates a single-node AKS cluster and deletes its
resource group after the experiment, including on failure.

After the Collector rolls out, the pipeline waits 30 seconds before creating the
probe Pod so the receiver has time to establish its watches.

The Collector watches Pods with `app=otel-object-probe` in
`otel-object-telemetry`. Kubernetes Events don't inherit the target Pod's
labels, so the receiver watches core `v1` Events by their `involvedObject`
kind and the name of the single labeled probe Pod. This is a fixed probe,
not a dynamic join between Events and Pod labels.

The **Print Collector pod and event records** task copies the Collector's
detailed debug output into the Azure DevOps task log. It fails if either kind
of record is missing after the capture window.
