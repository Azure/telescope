import azure_pipelines.ap.steps
import lib.const

GetCredentials = lambda serviceConnection: str, cluster: str, resourceGroup: str, subscription: str, file: str = "" -> steps.Step {
    GetCredentials2(
        cluster = cluster,
        resourceGroup = resourceGroup,
        subscription = subscription,
        file = file,
        serviceConnection = serviceConnection
    )
}

GetCredentials2 = lambda \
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
    AzCli(serviceConnection, "Get credentials for ${cluster}", script)
}
