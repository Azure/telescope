# Sourced by the ADO benchmark task after the single-GPU model is ready.
publish_benchmark_artifact() (
  # ADO also parses trace output; emit the upload command only on stdout.
  set +x
  printf '##vso[artifact.upload containerfolder=%s;artifactname=%s]%s\n' "$1" "$1" "$2"
)

start_serving_metrics() {
  local serving_ns=$1 mode=$2 target pod container ports
  bench_metrics_ns=$3
  metrics_name="serving-metrics-$mode"
  metrics_dir=$(mktemp -d)
  metrics_pid=""
  trap finish_serving_metrics EXIT
  if ! target=$(kubectl -n "$serving_ns" get pods --field-selector=status.phase=Running -o json |
    jq -er '[.items[] | select(.metadata.deletionTimestamp == null) as $p |
      .spec.containers[] | select(((.resources.limits["nvidia.com/gpu"] // "0") | tonumber) > 0) |
      [$p.metadata.name,.name,([.ports[]?.containerPort | tostring] | join(" "))]] |
      if length == 1 then .[0] | @tsv else error("Expected one GPU serving container") end'); then
    echo "##[warning]Cannot identify GPU serving container in $serving_ns" | tee "$metrics_dir/discovery.log"
    return 0
  fi
  IFS=$'\t' read -r pod container ports <<< "$target"
  printf '%s/%s:%s\n' "$serving_ns" "$pod" "$container" > "$metrics_dir/source.txt"
  kubectl exec -i -n "$serving_ns" "$pod" -c "$container" -- python3 -u - $ports \
    < kcl/gpu_cost_benchmark/scripts/serving_metrics.py \
    > "$metrics_dir/samples.csv" 2> "$metrics_dir/collector.log" &
  metrics_pid=$!
}

finish_serving_metrics() {
  if [[ -n "$metrics_pid" ]]; then
    kill "$metrics_pid" 2>/dev/null || true
    wait "$metrics_pid" 2>/dev/null || true
  fi
  if ! kubectl --request-timeout=30s logs -n "$bench_metrics_ns" job/vllm-bench |
    awk '/^CASE_WINDOW / {print}' > "$metrics_dir/case-windows.txt"; then
    echo "##[warning]Could not retrieve benchmark case windows"
  fi
  if ! grep -q '^20' "$metrics_dir/samples.csv" 2>/dev/null; then
    echo "##[warning]No serving samples collected; see $metrics_name"
  fi
  if tar -czf "$metrics_dir.tar.gz" -C "$metrics_dir" .; then
    publish_benchmark_artifact "$metrics_name" "$metrics_dir.tar.gz"
  else
    echo "##[warning]Could not archive $metrics_name"
  fi
}
