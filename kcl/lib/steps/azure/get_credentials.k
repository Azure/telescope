import azure_pipelines.ap.steps
import lib.const

GetCredentials = lambda \
    cluster: str, \
    resourceGroup: str, \
    subscription: str, \
    file: str = "", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    script = """
az aks get-credentials \\
  --name "${cluster}" \\
  --resource-group "${resourceGroup}" \\
  --subscription "${subscription}" \\
  --overwrite-existing"""
    script += " \\\n  -f ${file}\n" if file else "\n"
    AzCli("Get credentials for ${cluster}", script, serviceConnection = serviceConnection)
}
