import azure_pipelines.ap.steps
import lib.const

CreateVNet = lambda serviceConnection: str, resourceGroup: str, name: str, addressPrefixes: str, subscription: str, assignee: str = "" -> steps.Step {
    CreateVNet2(
        resourceGroup = resourceGroup,
        name = name,
        addressPrefixes = addressPrefixes,
        subscription = subscription,
        assignee = assignee,
        serviceConnection = serviceConnection
    )
}

CreateVNet2 = lambda \
    resourceGroup: str, \
    name: str, \
    addressPrefixes: str, \
    subscription: str, \
    assignee: str = "", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    AzCli(serviceConnection, "Create VNet ${name}", """
az network vnet create \\
  --resource-group "${resourceGroup}" \\
  --name "${name}" \\
  --address-prefixes ${addressPrefixes} \\
  --subscription "${subscription}"
""" + ("""
VNET_ID=$(az network vnet show \\
  --resource-group "${resourceGroup}" \\
  --name "${name}" \\
  --subscription "${subscription}" \\
  --query id -o tsv)

az role assignment create \\
  --scope $VNET_ID \\
  --role "Network Contributor" \\
  --assignee-object-id "${assignee}" \\
  --assignee-principal-type ServicePrincipal \\
  --subscription "${subscription}"
""" if assignee else ""))
}

CreateSubnet = lambda serviceConnection: str, resourceGroup: str, vnetName: str, name: str, addressPrefixes: str, subscription: str -> steps.Step {
    CreateSubnet2(
        resourceGroup = resourceGroup,
        vnetName = vnetName,
        name = name,
        addressPrefixes = addressPrefixes,
        subscription = subscription,
        serviceConnection = serviceConnection
    )
}

CreateSubnet2 = lambda \
    resourceGroup: str, \
    vnetName: str, \
    name: str, \
    addressPrefixes: str, \
    subscription: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    # Azure Pipelines step names only support alphanumeric characters and underscores.
    subnetStepName = "createSubnet_${name.replace('-', '_').replace('.', '_')}"
    AzCli(serviceConnection, "Create subnet ${name}", """
az network vnet subnet create \\
  --resource-group "${resourceGroup}" \\
  --vnet-name "${vnetName}" \\
  --name "${name}" \\
  --address-prefixes ${addressPrefixes} \\
  --subscription "${subscription}"

SUBNET_ID=$(az network vnet subnet show \\
  --resource-group "${resourceGroup}" \\
  --vnet-name "${vnetName}" \\
  --name "${name}" \\
  --subscription "${subscription}" \\
  --query id -o tsv)
echo "##vso[task.setvariable variable=${name.upper()}_SUBNET_ID;isOutput=true]$SUBNET_ID"
""", stepName=subnetStepName)
}
