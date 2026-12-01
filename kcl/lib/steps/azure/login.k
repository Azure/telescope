import azure_pipelines.ap.steps
import lib.const

Login = lambda serviceConnection: str, subscription: str, region: str -> steps.Step {
    Login2(
        subscription = subscription,
        region = region,
        serviceConnection = serviceConnection
    )
}

Login2 = lambda \
    subscription: str, \
    region: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    script = """
az account set --subscription "${subscription}"
az config set defaults.location="${region}"
az account show
"""
    AzCli(serviceConnection,"Login to Azure", script)
}
