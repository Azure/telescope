import azure_pipelines.ap.steps

InstallKubeLogin = lambda -> steps.Bash {
    steps.Bash {
        bash = """\
set -euo pipefail
cd "$(mktemp -d "$AGENT_TEMPDIRECTORY/kubelogin.XXXXXXXX")"
curl -fsSL --retry 3 -o kubelogin.zip https://github.com/Azure/kubelogin/releases/download/v0.2.22/kubelogin-linux-amd64.zip
echo "716cbcb1880bca8f0e976b8917d06fcfe04de2c1e737eaaabbb26e2782330119  kubelogin.zip" | sha256sum -c -
python3 -m zipfile -e kubelogin.zip .
chmod +x bin/linux_amd64/kubelogin
echo "##vso[task.prependpath]$PWD/bin/linux_amd64"
"""
        displayName = "Install kubelogin"
    }
}
