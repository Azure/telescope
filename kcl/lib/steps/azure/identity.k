import azure_pipelines.ap.steps
import lib.const

CreateManagedIdentity = lambda serviceConnection: str, subscription: str, resourceGroup: str, name: str, exportVar: str = "IDENTITY" -> steps.Step {
    CreateManagedIdentity2(
        subscription = subscription,
        resourceGroup = resourceGroup,
        name = name,
        exportVar = exportVar,
        serviceConnection = serviceConnection
    )
}

CreateManagedIdentity2 = lambda \
    subscription: str, \
    resourceGroup: str, \
    name: str, \
    exportVar: str = "IDENTITY", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    AzCli(serviceConnection, "Create managed identity ${name}", """
az identity create \\
  --resource-group "${resourceGroup}" \\
  --name "${name}" \\
  --subscription "${subscription}"

IDENTITY=$(az identity show \\
  --resource-group "${resourceGroup}" \\
  --name "${name}" \\
  --subscription "${subscription}")
echo "##vso[task.setvariable variable=${exportVar}_PRINCIPAL_ID;isOutput=true]$(echo "$IDENTITY" | jq -r '.principalId')"
echo "##vso[task.setvariable variable=${exportVar}_ID;isOutput=true]$(echo "$IDENTITY" | jq -r '.id')"
""", stepName="createManagedIdentity")
}