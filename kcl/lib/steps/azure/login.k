import azure_pipelines.ap.steps
import lib.const

Login = lambda \
    subscription: str, \
    region: str, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    script = """
az account set --subscription "${subscription}"
az config set defaults.location="${region}"
az account show
"""
    AzCli("Login to Azure", script, serviceConnection = serviceConnection)
}
