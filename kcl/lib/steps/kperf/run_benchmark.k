import azure_pipelines.ap.steps
import lib.const
import lib.steps.azure

# RunKperfBenchmark runs runkperf bench with the given subcommand and flow control settings.
# Results are written to resultPath (default /tmp/tmp_results.json) for collection by CollectKperfResult.
RunKperfBenchmark = lambda serviceConnection: str, benchmarkSubcmd: str, benchmarkSubcmdArgs: str, flowcontrol: str, kubeconfig: str, runnerImage: str, resultPath: str = "/tmp/tmp_results.json" -> steps.Step {
    RunKperfBenchmark2(
        benchmarkSubcmd = benchmarkSubcmd,
        benchmarkSubcmdArgs = benchmarkSubcmdArgs,
        flowcontrol = flowcontrol,
        kubeconfig = kubeconfig,
        runnerImage = runnerImage,
        resultPath = resultPath,
        serviceConnection = serviceConnection
    )
}

RunKperfBenchmark2 = lambda \
    benchmarkSubcmd: str, \
    benchmarkSubcmdArgs: str, \
    flowcontrol: str, \
    kubeconfig: str, \
    runnerImage: str, \
    resultPath: str = "/tmp/tmp_results.json", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    azure.AzCli(
        serviceConnection,
        "Run kperf benchmark (${benchmarkSubcmd}, flowcontrol=${flowcontrol})",
        """
set -euo pipefail

runkperf -v 3 bench \\
  --kubeconfig="${kubeconfig}" \\
  --runner-image="${runnerImage}" \\
  --runner-flowcontrol="${flowcontrol}" \\
  --result "${resultPath}" \\
  ${benchmarkSubcmd} ${benchmarkSubcmdArgs}
""")
}

# Tune initialDelaySeconds based on the known workload duration to minimise exposure
# to network disruption while fetching results over a port-forward connection.
FetchKperfRunnerGroupResult = lambda serviceConnection: str, displayName: str = "Fetch kperf runner group result", resultPath: str = "", initialDelaySeconds: int = 0, timeoutInMinutes: int = 15 -> steps.Step {
    FetchKperfRunnerGroupResult2(
        displayName = displayName,
        resultPath = resultPath,
        initialDelaySeconds = initialDelaySeconds,
        timeoutInMinutes = timeoutInMinutes,
        serviceConnection = serviceConnection
    )
}

FetchKperfRunnerGroupResult2 = lambda \
    displayName: str = "Fetch kperf runner group result", \
    resultPath: str = "", \
    initialDelaySeconds: int = 0, \
    timeoutInMinutes: int = 15, \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    assert initialDelaySeconds >= 0, "initialDelaySeconds must be non-negative"
    azure.AzCli(
        serviceConnection,
        displayName,
        """
set -euo pipefail
sleep ${initialDelaySeconds}
attempt=0
max_attempts=5
until kperf rg result --wait${' | tee "' + resultPath + '"' if resultPath else ""}; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge "$max_attempts" ]; then
    exit 1
  fi
  echo "attempt $attempt failed; retry in 10s" >&2
  sleep 10
done
""",
        continueOnError=True,
        timeoutInMinutes=timeoutInMinutes)
}

# RunKperfRunnerGroup runs `kperf rg run` with the specified runner image, runner
# group manifest, optional flow control setting, and optional affinity selector.
RunKperfRunnerGroup = lambda serviceConnection: str, runnerImage: str, runnerGroup: str, flowcontrol: str = "", affinity: str = "", displayName: str = "Run kperf runner group" -> steps.Step {
    RunKperfRunnerGroup2(
        runnerImage = runnerImage,
        runnerGroup = runnerGroup,
        flowcontrol = flowcontrol,
        affinity = affinity,
        displayName = displayName,
        serviceConnection = serviceConnection
    )
}

RunKperfRunnerGroup2 = lambda \
    runnerImage: str, \
    runnerGroup: str, \
    flowcontrol: str = "", \
    affinity: str = "", \
    displayName: str = "Run kperf runner group", \
    serviceConnection: str = const.DEFAULT_SERVICE_CONNECTION \
    -> steps.Step {
    azure.AzCli(
        serviceConnection,
        displayName,
        """
set -euo pipefail
set -x

run_rg() {
  args=(
    rg run
    --runner-image="${runnerImage}"
    --runnergroup="${runnerGroup}"
  )
  if [ -n "${flowcontrol}" ]; then
    args+=(--runner-flowcontrol="${flowcontrol}")
  fi
  if [ -n "${affinity}" ]; then
    args+=(--affinity="${affinity}")
  fi
  kperf "\${args[@]}"
}

cleanup_rg() {
  kperf rg delete || true
  kubectl -n runnergroups-kperf-io delete pod runnergroup-server \\
    --force --grace-period=0 --ignore-not-found=true --timeout=120s || true
}

cleanup_rg

attempt=0
max_attempts=10
until run_rg; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge "$max_attempts" ]; then
    echo "kperf rg run failed after $attempt attempts" >&2
    kubectl -n runnergroups-kperf-io get pods -o wide || true
    kubectl -n runnergroups-kperf-io describe pod runnergroup-server || true
    kubectl -n runnergroups-kperf-io get events --sort-by=.lastTimestamp | tail -50 || true
    exit 1
  fi
  cleanup_rg
  echo "attempt $attempt failed; cleaning up and retrying in 120s" >&2
  sleep 120
done
""")
}
