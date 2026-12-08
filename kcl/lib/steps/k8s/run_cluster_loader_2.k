import azure_pipelines.ap.steps
import lib.steps.azure

MAX_CONSECUTIVE_APISERVER_ERRORS = 20

# Each manifest must identify exactly one Job by name and namespace.
RunClusterLoader2 = lambda \
    serviceConnection: str, \
    manifest: str, \
    delayedManifest: str = "", \
    delaySeconds: int = 0, \
    backgroundCommand: str = "" \
    -> steps.Step {
    assert delaySeconds >= 0, "delaySeconds must not be negative"
    assert delayedManifest or delaySeconds == 0, "delaySeconds requires delayedManifest"
    assert not delayedManifest or delayedManifest != manifest, "CL2 manifests must be distinct"
    delayedSetup = """
delayed_manifest_path="$(Pipeline.Workspace)/s/${delayedManifest}"
delayed_job_details="$(job_reference "$delayed_manifest_path")" || exit 1
read -r delayed_job_name delayed_namespace <<< "$delayed_job_details"
if [ "$job_name" = "$delayed_job_name" ] && [ "$namespace" = "$delayed_namespace" ]; then
  echo "The delayed CL2 Job must have a distinct name or namespace." >&2
  exit 1
fi
""" if delayedManifest else ""
    waitScript = """
wait_for_job "$job_name" "$namespace" &
first_job_pid=$!

run_delayed_job() (
  start_time=""
  for attempt in $(seq 1 ${MAX_CONSECUTIVE_APISERVER_ERRORS}); do
    if start_time="$(kubectl get job "$job_name" --namespace="$namespace" -o jsonpath='{.status.startTime}')" && [ -n "$start_time" ]; then
      break
    fi
    echo "Waiting for CL2 Job $namespace/$job_name startTime ($attempt/${MAX_CONSECUTIVE_APISERVER_ERRORS})." >&2
    start_time=""
    sleep 30
  done
  if [ -z "$start_time" ]; then
    echo "Unable to determine CL2 Job $namespace/$job_name startTime." >&2
    exit 1
  fi
  start_seconds="$(date -u -d "$start_time" +%s)" || exit 1
  remaining_seconds=$((start_seconds + ${delaySeconds} - $(date +%s)))
  echo "CL2 Job $namespace/$job_name started at $start_time; launching $delayed_namespace/$delayed_job_name ${delaySeconds} seconds later."
  if [ "$remaining_seconds" -gt 0 ]; then
    sleep "$remaining_seconds"
  fi
  apply_job "$delayed_manifest_path" "$delayed_namespace" || exit 1
  wait_for_job "$delayed_job_name" "$delayed_namespace"
)

# A failed first Job must not cancel the timer or trigger cluster cleanup.
run_delayed_job
delayed_status=$?
wait "$first_job_pid"
first_status=$?
echo "CL2 Job exit statuses: first=$first_status delayed=$delayed_status"
if [ "$first_status" -ne 0 ] || [ "$delayed_status" -ne 0 ]; then
  exit 1
fi
""" if delayedManifest else """
wait_for_job "$job_name" "$namespace"
"""
    backgroundSetup = """
background_owner=$BASHPID
stop_background() {
  local result=$?
  if [ "$BASHPID" != "$background_owner" ]; then
    return
  fi
  if kill -0 "$background_pid" 2>/dev/null; then
    kill "$background_pid"
  fi
  wait "$background_pid"
  local background_status=$?
  if [ "$background_status" -ne 0 ] && [ "$background_status" -ne 143 ]; then
    echo "##vso[task.logissue type=warning]CL2 background process exited with status $background_status; inspect its logs."
  fi
  exit "$result"
}
(
  trap - EXIT
  ${backgroundCommand}
) &
background_pid=$!
trap stop_background EXIT
""" if backgroundCommand else ""
    script = """
set +eo pipefail

job_reference() {
  local manifest_path="$1"
  local job_details
  job_details="$(kubectl create --dry-run=client --validate=false -f "$manifest_path" -o go-template='{{if eq .kind "Job"}}{{if .metadata.name}}{{.metadata.name}}{{end}} {{if .metadata.namespace}}{{.metadata.namespace}}{{end}}{{"\\n"}}{{end}}')" || return 1
  local jobs
  mapfile -t jobs < <(printf '%s' "$job_details")
  if [ "\${#jobs[@]}" -ne 1 ]; then
    echo "Expected exactly one CL2 Job in $manifest_path, found \${#jobs[@]}" >&2
    return 1
  fi
  local job_name namespace
  read -r job_name namespace <<< "\${jobs[0]}"
  if [ -z "$job_name" ] || [ -z "$namespace" ]; then
    echo "CL2 Job must have metadata.name and metadata.namespace" >&2
    return 1
  fi
  printf '%s %s\\n' "$job_name" "$namespace"
}

apply_job() {
  local manifest_path="$1"
  local namespace="$2"
  local namespace_manifest
  namespace_manifest="$(kubectl create namespace "$namespace" --dry-run=client -o yaml)" || return 1
  printf '%s\\n' "$namespace_manifest" | kubectl apply -f - || return 1
  kubectl apply -f "$manifest_path"
}

wait_for_job() (
  job_name="$1"
  namespace="$2"
  kubectl_error="$(mktemp)" || exit 1
  trap 'rm -f "$kubectl_error"' EXIT
  consecutive_errors=0
  while true; do
    conditions="$(kubectl get job "$job_name" --namespace="$namespace" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type}{"\\n"}{end}' 2>"$kubectl_error")"
    kubectl_exit_code=$?
    if [ $kubectl_exit_code -ne 0 ]; then
      consecutive_errors=$((consecutive_errors + 1))
      echo "kubectl get job $job_name failed (exit_code=$kubectl_exit_code, consecutive=$consecutive_errors/${MAX_CONSECUTIVE_APISERVER_ERRORS}):"
      cat "$kubectl_error"
      if [ "$consecutive_errors" -ge "${MAX_CONSECUTIVE_APISERVER_ERRORS}" ]; then
        echo "Unable to read CL2 Job $job_name for $consecutive_errors consecutive polls; aborting."
        exit 1
      fi
      sleep 30
      continue
    fi
    consecutive_errors=0

    while IFS= read -r condition; do
      case "$condition" in
        Failed)
          echo "CL2 Job $job_name failed"
          kubectl get job "$job_name" --namespace="$namespace" -o yaml || echo "Unable to fetch CL2 Job $job_name failure details."
          exit 1
          ;;
        Complete)
          echo "CL2 Job $job_name completed successfully"
          exit 0
          ;;
      esac
    done <<< "$conditions"

    kubectl get pods --namespace="$namespace" -l "job-name=$job_name" -o wide || echo "Unable to list CL2 pods; retrying on the next poll."
    sleep 30
  done
)

manifest_path="$(Pipeline.Workspace)/s/${manifest}"
job_details="$(job_reference "$manifest_path")" || exit 1
read -r job_name namespace <<< "$job_details"
${delayedSetup}${backgroundSetup}
apply_job "$manifest_path" "$namespace" || exit 1
${waitScript}
"""
    azure.AzCli(serviceConnection, "Run cluster loader 2", script)
}
