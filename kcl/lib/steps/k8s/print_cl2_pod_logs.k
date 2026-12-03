import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

PrintCl2PodLogs = lambda \
    namespace: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    script = """
for pod in $(kubectl get pods --namespace="${namespace}" -l job-name=cl2 -o jsonpath='{.items[*].metadata.name}'); do
  echo "===== Logs for pod: $pod ====="
  kubectl logs --namespace="${namespace}" "$pod" || true
done
"""
    azure.AzCli("Print cl2 pod logs", script, serviceConnection = serviceConnection)
}
