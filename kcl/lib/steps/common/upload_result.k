import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

UploadResult = lambda \
    storageAccount: str, \
    subscription: str, \
    container: str, \
    localFile: str = "/tmp/run-result.json", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    azure.AzCli(
        "Upload result to storage account",
        """
az storage blob upload \\
  --account-name "${storageAccount}" \\
  --subscription "${subscription}" \\
  --container-name "${container}" \\
  --name "$(RUN_ID)/run-result.json" \\
  --file ${localFile} \\
  --auth-mode key
""",
        serviceConnection = serviceConnection)
}
