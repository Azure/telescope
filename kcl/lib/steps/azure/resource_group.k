import azure_pipelines.ap.steps
import lib.const

CreateResourceGroup = lambda serviceConnection: str, name: str, location: str, subscription: str, tags: str = "", condition: str = Undefined -> steps.Step {
    CreateResourceGroup2(
        name = name,
        location = location,
        subscription = subscription,
        tags = tags,
        condition = condition,
        serviceConnection = serviceConnection
    )
}

CreateResourceGroup2 = lambda \
    name: str, \
    location: str, \
    subscription: str, \
    tags: str = "", \
    condition: str = Undefined, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    script = """
az group create \\
  --name "${name}" \\
  --location "${location}" \\
  --subscription "${subscription}" \\
${"--tags " + tags if tags else ""}
"""
    AzCli(
        serviceConnection,
        "Create resource group in ${location} (${subscription})",
        script,
        condition = condition)
}

DeleteResourceGroup = lambda serviceConnection: str, name: str, subscription: str, condition: str = "always()" -> steps.Step {
    DeleteResourceGroup2(
        name = name,
        subscription = subscription,
        condition = condition,
        serviceConnection = serviceConnection
    )
}

DeleteResourceGroup2 = lambda \
    name: str, \
    subscription: str, \
    condition: str = "always()", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    # Azure platform-initiated rolling upgrades (e.g. "VM Agent Rolling Upgrade")
    # block deletion with a 409 ResourceGroupDeletionBlocked / OperationNotAllowed
    # error. Cancel in-progress VMSS rolling upgrades in the AKS node (MC_)
    # resource groups before deleting. This is a no-op when the resource group
    # contains no AKS clusters or no active upgrades.
    script = """
for NODE_RG in $(az aks list \\
  --resource-group "${name}" \\
  --subscription "${subscription}" \\
  --query "[].nodeResourceGroup" \\
  --output tsv); do
  echo "Checking VMSS rolling upgrades in node resource group: $NODE_RG"
  for VMSS in $(az vmss list \\
    --resource-group "$NODE_RG" \\
    --subscription "${subscription}" \\
    --query "[].name" \\
    --output tsv); do
    echo "Attempting to cancel rolling upgrade for VMSS: $VMSS"
    az vmss rolling-upgrade cancel \\
      --resource-group "$NODE_RG" \\
      --name "$VMSS" \\
      --subscription "${subscription}" \\
      && echo "Cancelled rolling upgrade for $VMSS." \\
      || echo "No active rolling upgrade to cancel for $VMSS (or cancel not applicable)."
  done
done

az group delete --name "${name}" --subscription "${subscription}" --yes
"""
    AzCli(
        serviceConnection,
        "Delete resource group (${subscription})",
        script,
        condition = condition)
}
