import azure_pipelines.ap.steps
import lib.const

AzCli = lambda serviceConnection: str, displayName: str, script: str, condition: str = Undefined, continueOnError: bool = Undefined, stepName: str = Undefined, timeoutInMinutes: int = Undefined, env: {str: str} = Undefined -> steps.Step {
    AzCli2(
        displayName = displayName,
        script = script,
        condition = condition,
        continueOnError = continueOnError,
        stepName = stepName,
        timeoutInMinutes = timeoutInMinutes,
        env = env,
        serviceConnection = serviceConnection
    )
}

AzCli2 = lambda \
    displayName: str, \
    script: str, \
    condition: str = Undefined, \
    continueOnError: bool = Undefined, \
    stepName: str = Undefined, \
    timeoutInMinutes: int = Undefined, \
    env: {str: str} = Undefined, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    steps.Task {
        task = "AzureCLI@2"
        inputs = {
            azureSubscription = serviceConnection,
            scriptType = "bash"
            scriptLocation = "inlineScript"
            inlineScript = "set -exo pipefail\n" + script
        }
        displayName = displayName
        condition = condition
        continueOnError = continueOnError
        name = stepName
        timeoutInMinutes = timeoutInMinutes
        env = env
    }
}