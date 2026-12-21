import azure_pipelines.ap.steps

InstallKubeLogin = lambda gitHubConnection: str = "telescope (1)" -> steps.Task {
    steps.Task {
        task = "KubeloginInstaller@0"
        displayName = "Install kubelogin"
        inputs.gitHubConnection = gitHubConnection
        env.USE_AUTHORIZATION_FOR_API_CALL = "true"
    }
}
