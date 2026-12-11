import azure_pipelines.ap
import azure_pipelines.ap.jobs.job
import lib.const
import lib.steps.azure
import lib.steps.common

SUBSCRIPTION_ID = "f6e2f77f-9959-42ad-87f0-c30a6abc0133"
SERVICE_CONNECTION = const.DEFAULT_SERVICE_CONNECTION
LOCATION = "australiaeast"

RESOURCE_GROUP_DIRECT = "$(RUN_ID)"
CLUSTER_DIRECT = "ai-inference-cost"

RESOURCE_GROUP_AIM = "aimgr-$(Build.BuildId)"
CLUSTER_AIM = "ai-aimanager-bench"
AIMANAGER_NAME = "aimgr-bench"
AIMANAGER_NAMESPACE = "bench"
AIMANAGER_DEPLOYMENT = "qwen35-9b"
AIMANAGER_MODEL_ID = "Qwen/Qwen3.5-9B"

NAMESPACE = "vllm-benchmark"

GPU_POOL = "gpupool"
GPU_VM_SIZE = "Standard_NC40ads_H100_v5"
GPU_NODE_COUNT = 1
GPU_NODE_HOURLY_COST_USD = "6.98"
BENCH_POOL = "benchpool"
BENCH_VM_SIZE = "Standard_D4s_v5"
BENCH_NODE_COUNT = 1

DIRECT_MODEL = "Qwen/Qwen3.5-9B"
VLLM_IMAGE = "vllm/vllm-openai:latest"

TARGET_DURATION_SECONDS = 60
CASE_TIMEOUT_SECONDS = 1200
INPUT_TOKENS = 1024
OUTPUT_TOKENS = 512
BENCHMARK_CASE_SPECS = "30:512:128 35:512:128 40:512:128 5:1024:512 10:1024:512 15:1024:512 1:2048:2048 2:2048:2048 3:2048:2048 5:2048:2048"

createDirectAksClusterScript = """
az version
az upgrade --yes --only-show-errors || echo "Azure CLI upgrade failed or is unavailable on this agent; continuing with installed CLI."
az config set extension.dynamic_install_allow_preview=true
az extension add --name aks-preview --upgrade --allow-preview true || az extension add --name aks-preview --upgrade || az extension update --name aks-preview || true
az version

GPU_NODEPOOL_FLAGS="--gpu-driver Install"
if az aks nodepool add --help 2>/dev/null | grep -q -- "--enable-managed-gpu"; then
  GPU_NODEPOOL_FLAGS="--enable-managed-gpu=true"
fi
echo "Using GPU node pool flags: $GPU_NODEPOOL_FLAGS"

az aks create \\
  --name "${CLUSTER_DIRECT}" \\
  --resource-group "${RESOURCE_GROUP_DIRECT}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --location "${LOCATION}" \\
  --tier standard \\
  --nodepool-name systempool \\
  --node-count 3 \\
  --node-vm-size "Standard_D8s_v5" \\
  --network-plugin azure \\
  --network-plugin-mode overlay \\
  --pod-cidr 10.64.0.0/10 \\
  --service-cidr 10.0.0.0/16 \\
  --dns-service-ip 10.0.0.10 \\
  --outbound-type managedNATGateway \\
  --enable-managed-identity \\
  --enable-aad \\
  --enable-azure-rbac \\
  --generate-ssh-keys

bash kcl/gpu_cost_benchmark/scripts/add_nodepool.sh \\
  --cluster-name "${CLUSTER_DIRECT}" \\
  --resource-group "${RESOURCE_GROUP_DIRECT}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --name "${GPU_POOL}" \\
  --node-vm-size "${GPU_VM_SIZE}" \\
  --node-count 0 \\
  --node-taints sku=gpu:NoSchedule \\
  $GPU_NODEPOOL_FLAGS

bash kcl/gpu_cost_benchmark/scripts/add_nodepool.sh \\
  --cluster-name "${CLUSTER_DIRECT}" \\
  --resource-group "${RESOURCE_GROUP_DIRECT}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --name "${BENCH_POOL}" \\
  --node-vm-size "${BENCH_VM_SIZE}" \\
  --node-count ${BENCH_NODE_COUNT} \\
  --node-taints workload=bench:NoSchedule

for i in $(seq 1 60); do
  GPU_POOL_STATE=$(az aks nodepool show \\
    --cluster-name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${GPU_POOL}" \\
    --query provisioningState -o tsv)
  BENCH_POOL_STATE=$(az aks nodepool show \\
    --cluster-name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${BENCH_POOL}" \\
    --query provisioningState -o tsv)
  CLUSTER_STATE=$(az aks show \\
    --name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --query provisioningState -o tsv)
  echo "Cluster provisioningState: $CLUSTER_STATE; GPU nodepool provisioningState: $GPU_POOL_STATE; bench nodepool provisioningState: $BENCH_POOL_STATE"
  if [ "$CLUSTER_STATE" = "Succeeded" ] && [ "$GPU_POOL_STATE" = "Succeeded" ] && [ "$BENCH_POOL_STATE" = "Succeeded" ]; then
    break
  fi
  sleep 30
done

if [ "$CLUSTER_STATE" != "Succeeded" ] || [ "$GPU_POOL_STATE" != "Succeeded" ] || [ "$BENCH_POOL_STATE" != "Succeeded" ]; then
  echo "AKS cluster, GPU nodepool, or bench nodepool did not reach Succeeded before scale-out test."
  az aks nodepool show \\
    --cluster-name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${GPU_POOL}" -o json
  az aks nodepool show \\
    --cluster-name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${BENCH_POOL}" -o json
  exit 1
fi
"""

benchmarkDirectAksScript = """
if ! command -v kubelogin >/dev/null 2>&1; then
  KUBELOGIN_BIN="$HOME/.azure-kubelogin/kubelogin"
  KUBECTL_BIN="$HOME/.azure-kubectl/kubectl"
  az aks install-cli --install-location "$KUBECTL_BIN" --kubelogin-install-location "$KUBELOGIN_BIN"
  export PATH="$(dirname "$KUBELOGIN_BIN"):$PATH"
fi
kubelogin convert-kubeconfig -l azurecli

kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -

GPU_SCALE_START_SECONDS=$(date +%s)
SCALE_SUCCEEDED=false
for i in $(seq 1 20); do
  if az aks nodepool scale \\
    --cluster-name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${GPU_POOL}" \\
    --node-count ${GPU_NODE_COUNT}; then
    SCALE_SUCCEEDED=true
    break
  fi
  echo "GPU nodepool scale attempt $i failed, likely due to a transient AKS operation conflict. Retrying in 30s..."
  sleep 30
done

if [ "$SCALE_SUCCEEDED" != "true" ]; then
  echo "Failed to scale GPU nodepool after retries."
  az aks nodepool show \\
    --cluster-name "${CLUSTER_DIRECT}" \\
    --resource-group "${RESOURCE_GROUP_DIRECT}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${GPU_POOL}" -o json
  exit 1
fi

wait_for_gpu_allocatable() {
  attempts="$1"
  GPU_ALLOCATABLE=""
  for i in $(seq 1 "$attempts"); do
    GPU_ALLOCATABLE=$(kubectl get nodes -l kubernetes.azure.com/agentpool="${GPU_POOL}" -o jsonpath='{.items[0].status.allocatable.nvidia\.com/gpu}' 2>/dev/null || true)
    echo "GPU allocatable on ${GPU_POOL}: $GPU_ALLOCATABLE"
    if [ "$GPU_ALLOCATABLE" = "1" ]; then
      GPU_READY_SECONDS=$(($(date +%s) - GPU_SCALE_START_SECONDS))
      return 0
    fi
    sleep 30
  done
  return 1
}

if ! wait_for_gpu_allocatable 20; then
  echo "GPU is not allocatable yet; installing the NVIDIA device plugin for self-managed GPU setup."
  kubectl apply -f https://raw.githubusercontent.com/NVIDIA/k8s-device-plugin/v0.17.1/deployments/static/nvidia-device-plugin.yml
  kubectl -n kube-system patch daemonset nvidia-device-plugin-daemonset --type='merge' -p '{"spec":{"template":{"spec":{"nodeSelector":{"kubernetes.azure.com/agentpool":"${GPU_POOL}"},"tolerations":[{"key":"sku","operator":"Equal","value":"gpu","effect":"NoSchedule"},{"key":"nvidia.com/gpu","operator":"Exists","effect":"NoSchedule"}]}}}}'
  kubectl -n kube-system rollout status daemonset/nvidia-device-plugin-daemonset --timeout=15m
  wait_for_gpu_allocatable 60
fi

if [ "$GPU_ALLOCATABLE" != "1" ]; then
  kubectl get nodes -l kubernetes.azure.com/agentpool="${GPU_POOL}" -o wide
  kubectl describe nodes -l kubernetes.azure.com/agentpool="${GPU_POOL}"
  kubectl -n kube-system get pods -l name=nvidia-device-plugin-ds -o wide
  kubectl -n kube-system logs daemonset/nvidia-device-plugin-daemonset --all-containers=true --tail=200 || true
  exit 1
fi

VLLM_DEPLOY_START_SECONDS=$(date +%s)
cat <<EOF | kubectl apply -f -
apiVersion: apps/v1
kind: Deployment
metadata:
  name: vllm
  namespace: ${NAMESPACE}
spec:
  replicas: 1
  progressDeadlineSeconds: 1800
  selector:
    matchLabels:
      app: vllm
  template:
    metadata:
      labels:
        app: vllm
    spec:
      enableServiceLinks: false
      nodeSelector:
        kubernetes.azure.com/agentpool: ${GPU_POOL}
      tolerations:
      - key: sku
        operator: Equal
        value: gpu
        effect: NoSchedule
      containers:
      - name: vllm
        image: ${VLLM_IMAGE}
        args:
        - --model
        - ${DIRECT_MODEL}
        - --host
        - 0.0.0.0
        - --port
        - "8000"
        ports:
        - containerPort: 8000
        resources:
          limits:
            nvidia.com/gpu: 1
        readinessProbe:
          httpGet:
            path: /health
            port: 8000
          initialDelaySeconds: 60
          periodSeconds: 15
---
apiVersion: v1
kind: Service
metadata:
  name: vllm
  namespace: ${NAMESPACE}
spec:
  selector:
    app: vllm
  ports:
  - port: 8000
    targetPort: 8000
EOF

if ! kubectl rollout status deployment/vllm --namespace="${NAMESPACE}" --timeout=35m; then
  kubectl get pods --namespace="${NAMESPACE}" -o wide
  kubectl get events --namespace="${NAMESPACE}" --sort-by=.lastTimestamp
  kubectl describe deployment/vllm --namespace="${NAMESPACE}"
  kubectl describe pods --namespace="${NAMESPACE}"
  kubectl logs --namespace="${NAMESPACE}" deployment/vllm --all-containers=true --tail=200 || true
  exit 1
fi
VLLM_READY_EPOCH=$(date +%s)
VLLM_READY_SECONDS=$((VLLM_READY_EPOCH - VLLM_DEPLOY_START_SECONDS))

VLLM_POD=$(kubectl get pod --namespace="${NAMESPACE}" -l app=vllm -o jsonpath='{.items[0].metadata.name}')
kubectl logs --namespace="${NAMESPACE}" "$VLLM_POD" > /tmp/vllm-server.log || true
kubectl get pod --namespace="${NAMESPACE}" "$VLLM_POD" -o json > /tmp/vllm-pod.json
kubectl get events --namespace="${NAMESPACE}" --field-selector involvedObject.name="$VLLM_POD" -o json > /tmp/vllm-pod-events.json || echo '{"items":[]}' > /tmp/vllm-pod-events.json
python3 kcl/gpu_cost_benchmark/scripts/startup_metrics.py \\
  --pod-events /tmp/vllm-pod-events.json \\
  --pod-json /tmp/vllm-pod.json \\
  --server-log /tmp/vllm-server.log \\
  --ready-epoch "$VLLM_READY_EPOCH" \\
  --output /tmp/startup-metrics.json

MODEL_LOAD_SECONDS=$(python3 kcl/gpu_cost_benchmark/scripts/model_load_seconds.py --startup-metrics /tmp/startup-metrics.json)

source kcl/gpu_cost_benchmark/scripts/serving_metrics.sh
start_serving_metrics "${NAMESPACE}" direct-aks "${NAMESPACE}"
START_SECONDS=$(date +%s)

cat <<'EOF' | kubectl apply -f -
apiVersion: batch/v1
kind: Job
metadata:
  name: vllm-bench
  namespace: ${NAMESPACE}
spec:
  backoffLimit: 2
  template:
    spec:
      enableServiceLinks: false
      nodeSelector:
        kubernetes.azure.com/agentpool: ${BENCH_POOL}
      tolerations:
      - key: workload
        operator: Equal
        value: bench
        effect: NoSchedule
      restartPolicy: Never
      containers:
      - name: bench
        image: ${VLLM_IMAGE}
        resources:
          requests:
            cpu: "2"
            memory: "4Gi"
          limits:
            cpu: "4"
            memory: "8Gi"
        command:
        - bash
        - -lc
        - |
          set -euo pipefail
          echo "[]" > /tmp/vllm-bench-results.json
          for CASE_SPEC in ${BENCHMARK_CASE_SPECS}; do
            IFS=':' read -r CASE_RPS CASE_INPUT_TOKENS CASE_OUTPUT_TOKENS <<< "$CASE_SPEC"
            if [ -z "$CASE_RPS" ] || [ -z "$CASE_INPUT_TOKENS" ] || [ -z "$CASE_OUTPUT_TOKENS" ]; then
              echo "Invalid CASE_SPEC='$CASE_SPEC' (rps/input/output must all be non-empty)." >&2
              exit 1
            fi
            CASE_NAME="in\${CASE_INPUT_TOKENS}-out\${CASE_OUTPUT_TOKENS}-rps\${CASE_RPS}"
            CASE_RESULT="/tmp/vllm-bench-result-\${CASE_NAME}.json"
            CASE_LOG_DIR="/tmp/vllm-bench-case-logs"
            mkdir -p "$CASE_LOG_DIR"
            CASE_STDOUT_LOG="$CASE_LOG_DIR/$CASE_NAME.stdout.log"
            CASE_STDERR_LOG="$CASE_LOG_DIR/$CASE_NAME.stderr.log"
            CASE_NUM_PROMPTS=$((CASE_RPS * ${TARGET_DURATION_SECONDS}))
            if [ "$CASE_NUM_PROMPTS" -le 0 ]; then
              echo "Computed CASE_NUM_PROMPTS=$CASE_NUM_PROMPTS for CASE_SPEC='$CASE_SPEC'; refusing to continue." >&2
              exit 1
            fi
            CASE_START_SECONDS=$(date +%s)
            echo "CASE_WINDOW $CASE_NAME start $(date -u +%FT%T.%3NZ)"
            echo "Running benchmark case \${CASE_NAME}"
            set +e
            timeout ${CASE_TIMEOUT_SECONDS}s vllm bench serve \\
              --backend openai-chat \\
              --base-url http://vllm:8000 \\
              --endpoint /v1/chat/completions \\
              --model ${DIRECT_MODEL} \\
              --dataset-name random \\
              --random-input-len "$CASE_INPUT_TOKENS" \\
              --random-output-len "$CASE_OUTPUT_TOKENS" \\
              --request-rate "$CASE_RPS" \\
              --num-prompts "$CASE_NUM_PROMPTS" \\
              --save-result \\
              --result-filename "$CASE_RESULT" \
              >"$CASE_STDOUT_LOG" 2>"$CASE_STDERR_LOG"
            CASE_EXIT_CODE=$?
            echo "CASE_WINDOW $CASE_NAME end $(date -u +%FT%T.%3NZ)"
            set -e
            echo "__VLLM_CASE_JSON_BEGIN__ \${CASE_NAME} \${CASE_RPS} \${CASE_INPUT_TOKENS} \${CASE_OUTPUT_TOKENS} \${CASE_NUM_PROMPTS}"
            if [ "$CASE_EXIT_CODE" -eq 0 ] && [ -s "$CASE_RESULT" ]; then
              cat "$CASE_RESULT"
            else
              CASE_DURATION_SECONDS=$(($(date +%s) - CASE_START_SECONDS))
              SAFE_CASE_EXIT_CODE=\${CASE_EXIT_CODE:-1}
              SAFE_CASE_DURATION_SECONDS=\${CASE_DURATION_SECONDS:-0}
              SAFE_CASE_NUM_PROMPTS=\${CASE_NUM_PROMPTS:-0}
              SAFE_CASE_RPS=\${CASE_RPS:-0}
              printf '{"error":"benchmark_failed_or_timeout","exit_code":%s,"duration":%s,"completed":0,"failed":%s,"request_rate":%s,"request_throughput":0,"p99_ttft_ms":null,"stdout_log":"%s","stderr_log":"%s"}\\n' \
                "$SAFE_CASE_EXIT_CODE" "$SAFE_CASE_DURATION_SECONDS" "$SAFE_CASE_NUM_PROMPTS" "$SAFE_CASE_RPS" "$CASE_STDOUT_LOG" "$CASE_STDERR_LOG"
            fi
            printf '\\n__VLLM_CASE_JSON_END__\\n'
            if [ "$CASE_EXIT_CODE" -ne 0 ]; then
              echo "vllm bench failed for \${CASE_NAME} with exit code $CASE_EXIT_CODE; printing stderr/stdout tails for diagnosis."
              if [ -s "$CASE_STDERR_LOG" ]; then
                echo "__VLLM_CASE_STDERR_BEGIN__ \${CASE_NAME}"
                tail -n 200 "$CASE_STDERR_LOG"
                echo "__VLLM_CASE_STDERR_END__ \${CASE_NAME}"
              else
                echo "No stderr captured for \${CASE_NAME}."
              fi
              if [ -s "$CASE_STDOUT_LOG" ]; then
                echo "__VLLM_CASE_STDOUT_BEGIN__ \${CASE_NAME}"
                tail -n 120 "$CASE_STDOUT_LOG"
                echo "__VLLM_CASE_STDOUT_END__ \${CASE_NAME}"
              else
                echo "No stdout captured for \${CASE_NAME}."
              fi
              echo "Stopping RPS sweep after \${CASE_NAME}; benchmark failed or timed out with exit code $CASE_EXIT_CODE."
              break
            fi
          done
EOF

kubectl wait --for=condition=complete job/vllm-bench --namespace="${NAMESPACE}" --timeout=120m

END_SECONDS=$(date +%s)
DURATION_SECONDS=$((END_SECONDS - START_SECONDS))

BENCH_POD=$(kubectl get pod --namespace="${NAMESPACE}" -l job-name=vllm-bench -o jsonpath='{.items[0].metadata.name}')
HOST_CASE_LOG_ROOT="/tmp/vllm-bench-case-logs"
mkdir -p "$HOST_CASE_LOG_ROOT"
if [ -n "$BENCH_POD" ]; then
  if kubectl cp "${NAMESPACE}/$BENCH_POD:/tmp/vllm-bench-case-logs" "$HOST_CASE_LOG_ROOT" 2>/tmp/vllm-bench-kubectl-cp.err; then
    COPIED_CASE_LOG_DIR="$HOST_CASE_LOG_ROOT/vllm-bench-case-logs"
    if [ -d "$COPIED_CASE_LOG_DIR" ]; then
      echo "Exported per-case vLLM logs to $COPIED_CASE_LOG_DIR"
      find "$COPIED_CASE_LOG_DIR" -maxdepth 1 -type f -print | sort || true
      if [ -n "$BUILD_ARTIFACTSTAGINGDIRECTORY" ]; then
        DEST_CASE_LOG_DIR="$BUILD_ARTIFACTSTAGINGDIRECTORY/vllm-bench-case-logs"
        rm -rf "$DEST_CASE_LOG_DIR"
        mkdir -p "$DEST_CASE_LOG_DIR"
        cp -r "$COPIED_CASE_LOG_DIR"/. "$DEST_CASE_LOG_DIR"/
        echo "##vso[artifact.upload containerfolder=vllm-bench-case-logs;artifactname=vllm-bench-case-logs]$DEST_CASE_LOG_DIR"
      fi
    fi
  else
    echo "Failed to copy per-case vLLM benchmark logs from benchmark pod."
    cat /tmp/vllm-bench-kubectl-cp.err || true
  fi
else
  echo "No pod found for completed vllm-bench job; skipping per-case log export."
fi
kubectl logs --namespace="${NAMESPACE}" "$BENCH_POD" | tee /tmp/vllm-bench.log
python3 kcl/gpu_cost_benchmark/scripts/parse_bench_results.py \\
  --log-file /tmp/vllm-bench.log \\
  --default-input-tokens ${INPUT_TOKENS} \\
  --default-output-tokens ${OUTPUT_TOKENS} \\
  --output /tmp/vllm-bench-results.json

TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
python3 kcl/gpu_cost_benchmark/scripts/aggregate_run_result.py \\
  --startup-metrics /tmp/startup-metrics.json \\
  --benchmark-results /tmp/vllm-bench-results.json \\
  --duration-seconds "$DURATION_SECONDS" \\
  --gpu-ready-seconds "$GPU_READY_SECONDS" \\
  --vllm-ready-seconds "$VLLM_READY_SECONDS" \\
  --model-load-seconds "$MODEL_LOAD_SECONDS" \\
  --gpu-node-count ${GPU_NODE_COUNT} \\
  --hourly-cost "${GPU_NODE_HOURLY_COST_USD}" \\
  --location "${LOCATION}" \\
  --cluster "${CLUSTER_DIRECT}" \\
  --model "${DIRECT_MODEL}" \\
  --gpu-vm-size "${GPU_VM_SIZE}" \\
  --target-duration-seconds ${TARGET_DURATION_SECONDS} \\
  --timestamp "$TIMESTAMP" \\
  --run-id "$(RUN_ID)" \\
  --run-url "$(System.TeamFoundationCollectionUri)$(System.TeamProject)/_build/results?buildId=$(Build.BuildId)" \\
  --pipeline-name "$(Build.DefinitionName)" \\
  --scenario "vllm-qwen35-9b-cost-efficiency-rps-sweep" \\
  --runtime "vllm" \\
  --serving-mode "direct_aks" \\
  --output /tmp/run-result.json

cat /tmp/run-result.json
"""

createAimanagerClusterScript = """
az version
az config set extension.dynamic_install_allow_preview=true
az extension add --name aks-preview --upgrade --allow-preview true || az extension add --name aks-preview --upgrade || az extension update --name aks-preview || true
az extension add --name aimanager --upgrade --allow-preview true || az extension update --name aimanager || true

az aks create \\
  --name "${CLUSTER_AIM}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --location "${LOCATION}" \\
  --tier standard \\
  --nodepool-name systempool \\
  --node-count 3 \\
  --node-vm-size "Standard_D8s_v5" \\
  --network-plugin azure \\
  --network-dataplane cilium \\
  --outbound-type managedNATGateway \\
  --enable-managed-identity \\
  --enable-aad \\
  --enable-azure-rbac \\
  --generate-ssh-keys

bash kcl/gpu_cost_benchmark/scripts/add_nodepool.sh \\
  --cluster-name "${CLUSTER_AIM}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --name "${GPU_POOL}" \\
  --node-vm-size "${GPU_VM_SIZE}" \\
  --node-count ${GPU_NODE_COUNT} \\
  --node-taints sku=gpu:NoSchedule \\
  --gpu-driver-mode DevicePlugin \\
  --enable-managed-gpu true

bash kcl/gpu_cost_benchmark/scripts/add_nodepool.sh \\
  --cluster-name "${CLUSTER_AIM}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --name "${BENCH_POOL}" \\
  --node-vm-size "${BENCH_VM_SIZE}" \\
  --node-count ${BENCH_NODE_COUNT} \\
  --node-taints workload=bench:NoSchedule

for i in $(seq 1 80); do
  CLUSTER_STATE=$(az aks show \\
    --name "${CLUSTER_AIM}" \\
    --resource-group "${RESOURCE_GROUP_AIM}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --query provisioningState -o tsv)
  GPU_POOL_STATE=$(az aks nodepool show \\
    --cluster-name "${CLUSTER_AIM}" \\
    --resource-group "${RESOURCE_GROUP_AIM}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${GPU_POOL}" \\
    --query provisioningState -o tsv)
  BENCH_POOL_STATE=$(az aks nodepool show \\
    --cluster-name "${CLUSTER_AIM}" \\
    --resource-group "${RESOURCE_GROUP_AIM}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --name "${BENCH_POOL}" \\
    --query provisioningState -o tsv)
  if [ "$CLUSTER_STATE" = "Succeeded" ] && [ "$GPU_POOL_STATE" = "Succeeded" ] && [ "$BENCH_POOL_STATE" = "Succeeded" ]; then
    break
  fi
  echo "Waiting for AKS + managed GPU + bench pools. cluster=$CLUSTER_STATE gpuPool=$GPU_POOL_STATE benchPool=$BENCH_POOL_STATE"
  sleep 30
done

if [ "$CLUSTER_STATE" != "Succeeded" ] || [ "$GPU_POOL_STATE" != "Succeeded" ] || [ "$BENCH_POOL_STATE" != "Succeeded" ]; then
  echo "AKS cluster, managed GPU nodepool, or bench nodepool failed to reach Succeeded."
  az aks show --name "${CLUSTER_AIM}" --resource-group "${RESOURCE_GROUP_AIM}" --subscription "${SUBSCRIPTION_ID}" -o json
  az aks nodepool show --cluster-name "${CLUSTER_AIM}" --resource-group "${RESOURCE_GROUP_AIM}" --subscription "${SUBSCRIPTION_ID}" --name "${GPU_POOL}" -o json
  az aks nodepool show --cluster-name "${CLUSTER_AIM}" --resource-group "${RESOURCE_GROUP_AIM}" --subscription "${SUBSCRIPTION_ID}" --name "${BENCH_POOL}" -o json
  exit 1
fi

CLUSTER_ID="/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${RESOURCE_GROUP_AIM}/providers/Microsoft.ContainerService/managedClusters/${CLUSTER_AIM}"
az aimanager create \\
  --name "${AIMANAGER_NAME}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --location "${LOCATION}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --cluster-id "$CLUSTER_ID"

for i in $(seq 1 60); do
  AIM_STATE=$(az aimanager show \\
    --name "${AIMANAGER_NAME}" \\
    --resource-group "${RESOURCE_GROUP_AIM}" \\
    --subscription "${SUBSCRIPTION_ID}" \\
    --query properties.provisioningState -o tsv)
  echo "AI Manager provisioningState: $AIM_STATE"
  if [ "$AIM_STATE" = "Succeeded" ]; then
    break
  fi
  if [ "$AIM_STATE" = "Failed" ]; then
    az aimanager show --name "${AIMANAGER_NAME}" --resource-group "${RESOURCE_GROUP_AIM}" --subscription "${SUBSCRIPTION_ID}" -o json
    exit 1
  fi
  sleep 30
done

if [ "$AIM_STATE" != "Succeeded" ]; then
  echo "AI Manager did not reach Succeeded."
  az aimanager show --name "${AIMANAGER_NAME}" --resource-group "${RESOURCE_GROUP_AIM}" --subscription "${SUBSCRIPTION_ID}" -o json
  exit 1
fi

az aimanager namespace create \\
  --name "${AIMANAGER_NAMESPACE}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --aimanager "${AIMANAGER_NAME}" \\
  --subscription "${SUBSCRIPTION_ID}"
"""

benchmarkAimanagerScript = """
if ! command -v kubelogin >/dev/null 2>&1; then
  KUBELOGIN_BIN="$HOME/.azure-kubelogin/kubelogin"
  KUBECTL_BIN="$HOME/.azure-kubectl/kubectl"
  az aks install-cli --install-location "$KUBECTL_BIN" --kubelogin-install-location "$KUBELOGIN_BIN"
  export PATH="$(dirname "$KUBELOGIN_BIN"):$PATH"
fi
kubelogin convert-kubeconfig -l azurecli

kubectl create namespace "${NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f -

DEPLOY_START_SECONDS=$(date +%s)
AIMANAGER_MODEL_RESOURCE_ID=$(az aimanager model list \\
  --location "${LOCATION}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --query "[?properties.modelId=='${AIMANAGER_MODEL_ID}'] | [0].id" -o tsv)

if [ -z "$AIMANAGER_MODEL_RESOURCE_ID" ]; then
  echo "Failed to resolve AI Manager catalog model resource ID for modelId=${AIMANAGER_MODEL_ID} in ${LOCATION}."
  az aimanager model list --location "${LOCATION}" --subscription "${SUBSCRIPTION_ID}" --query "[].properties.modelId" -o tsv | head -n 50 || true
  exit 1
fi

az aimanager namespace modeldeployment create \\
  --name "${AIMANAGER_DEPLOYMENT}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --aimanager "${AIMANAGER_NAME}" \\
  --namespace "${AIMANAGER_NAMESPACE}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --model-resource-id "$AIMANAGER_MODEL_RESOURCE_ID" \\
  --vm-size "${GPU_VM_SIZE}" \\
  --replicas 1

az aimanager namespace modeldeployment wait \\
  --name "${AIMANAGER_DEPLOYMENT}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --aimanager "${AIMANAGER_NAME}" \\
  --namespace "${AIMANAGER_NAMESPACE}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --created \\
  --interval 30 \\
  --timeout 7200

CURRENT_REPLICAS=$(az aimanager namespace modeldeployment show \\
  --name "${AIMANAGER_DEPLOYMENT}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --aimanager "${AIMANAGER_NAME}" \\
  --namespace "${AIMANAGER_NAMESPACE}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --query properties.status.currentReplicas -o tsv)
DESIRED_REPLICAS=$(az aimanager namespace modeldeployment show \\
  --name "${AIMANAGER_DEPLOYMENT}" \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --aimanager "${AIMANAGER_NAME}" \\
  --namespace "${AIMANAGER_NAMESPACE}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  --query properties.status.desiredReplicas -o tsv)
if [ -z "$CURRENT_REPLICAS" ]; then
  CURRENT_REPLICAS=0
fi
if [ -z "$DESIRED_REPLICAS" ]; then
  DESIRED_REPLICAS=0
fi

if [ "$CURRENT_REPLICAS" -lt 1 ] || [ "$DESIRED_REPLICAS" -lt 1 ]; then
  echo "AI Manager model deployment did not become ready (currentReplicas=$CURRENT_REPLICAS desiredReplicas=$DESIRED_REPLICAS)."
  az aimanager namespace modeldeployment show \\
    --name "${AIMANAGER_DEPLOYMENT}" \\
    --resource-group "${RESOURCE_GROUP_AIM}" \\
    --aimanager "${AIMANAGER_NAME}" \\
    --namespace "${AIMANAGER_NAMESPACE}" \\
    --subscription "${SUBSCRIPTION_ID}" -o json
  kubectl get inferenceset -A || true
  exit 1
fi

AIMANAGER_READY_SECONDS=$(($(date +%s) - DEPLOY_START_SECONDS))
GPU_READY_SECONDS=0
VLLM_READY_SECONDS=$AIMANAGER_READY_SECONDS
MODEL_LOAD_SECONDS=""

set +x
AIMANAGER_KEYS_JSON=$(az aimanager namespace list-accesskeys \\
  --resource-group "${RESOURCE_GROUP_AIM}" \\
  --aimanager "${AIMANAGER_NAME}" \\
  --name "${AIMANAGER_NAMESPACE}" \\
  --subscription "${SUBSCRIPTION_ID}" \\
  -o json)
AIMANAGER_ENDPOINT=$(echo "$AIMANAGER_KEYS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("endpoint",""))')
AIMANAGER_API_KEY=$(echo "$AIMANAGER_KEYS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("primaryKey",""))')
if [ -z "$AIMANAGER_ENDPOINT" ] || [ -z "$AIMANAGER_API_KEY" ]; then
  echo "AI Manager endpoint or key is empty."
  exit 1
fi

kubectl create secret generic vllm-bench-auth \
  --namespace "${NAMESPACE}" \
  --from-literal=OPENAI_API_KEY="$AIMANAGER_API_KEY" \
  --from-literal=OPENAI_BASE_URL="$AIMANAGER_ENDPOINT" \
  --dry-run=client -o yaml | kubectl apply -f -

cat > /tmp/startup-metrics.json <<EOF
{}
EOF

source kcl/gpu_cost_benchmark/scripts/serving_metrics.sh
start_serving_metrics "${AIMANAGER_NAMESPACE}" ai-manager "${NAMESPACE}"
START_SECONDS=$(date +%s)

cat <<'EOF' | kubectl apply -f -
apiVersion: batch/v1
kind: Job
metadata:
  name: vllm-bench
  namespace: ${NAMESPACE}
spec:
  backoffLimit: 2
  template:
    spec:
      enableServiceLinks: false
      nodeSelector:
        kubernetes.azure.com/agentpool: ${BENCH_POOL}
      tolerations:
      - key: workload
        operator: Equal
        value: bench
        effect: NoSchedule
      restartPolicy: Never
      containers:
      - name: bench
        image: ${VLLM_IMAGE}
        resources:
          requests:
            cpu: "2"
            memory: "4Gi"
          limits:
            cpu: "4"
            memory: "8Gi"
        env:
        - name: OPENAI_API_KEY
          valueFrom:
            secretKeyRef:
              name: vllm-bench-auth
              key: OPENAI_API_KEY
        - name: OPENAI_BASE_URL
          valueFrom:
            secretKeyRef:
              name: vllm-bench-auth
              key: OPENAI_BASE_URL
        command:
        - bash
        - -lc
        - |
          set -euo pipefail
          echo "[]" > /tmp/vllm-bench-results.json
          for CASE_SPEC in ${BENCHMARK_CASE_SPECS}; do
            IFS=':' read -r CASE_RPS CASE_INPUT_TOKENS CASE_OUTPUT_TOKENS <<< "$CASE_SPEC"
            if [ -z "$CASE_RPS" ] || [ -z "$CASE_INPUT_TOKENS" ] || [ -z "$CASE_OUTPUT_TOKENS" ]; then
              echo "Invalid CASE_SPEC='$CASE_SPEC' (rps/input/output must all be non-empty)." >&2
              exit 1
            fi
            CASE_NAME="in\${CASE_INPUT_TOKENS}-out\${CASE_OUTPUT_TOKENS}-rps\${CASE_RPS}"
            CASE_RESULT="/tmp/vllm-bench-result-\${CASE_NAME}.json"
            CASE_LOG_DIR="/tmp/vllm-bench-case-logs"
            mkdir -p "$CASE_LOG_DIR"
            CASE_STDOUT_LOG="$CASE_LOG_DIR/$CASE_NAME.stdout.log"
            CASE_STDERR_LOG="$CASE_LOG_DIR/$CASE_NAME.stderr.log"
            CASE_NUM_PROMPTS=$((CASE_RPS * ${TARGET_DURATION_SECONDS}))
            if [ "$CASE_NUM_PROMPTS" -le 0 ]; then
              echo "Computed CASE_NUM_PROMPTS=$CASE_NUM_PROMPTS for CASE_SPEC='$CASE_SPEC'; refusing to continue." >&2
              exit 1
            fi
            CASE_START_SECONDS=$(date +%s)
            echo "CASE_WINDOW $CASE_NAME start $(date -u +%FT%T.%3NZ)"
            echo "Running benchmark case \${CASE_NAME}"
            set +e
            timeout ${CASE_TIMEOUT_SECONDS}s vllm bench serve \\
              --backend openai-chat \\
              --base-url "$OPENAI_BASE_URL" \\
              --endpoint /chat/completions \\
              --model ${AIMANAGER_DEPLOYMENT} \\
              --tokenizer ${AIMANAGER_MODEL_ID} \\
              --dataset-name random \\
              --random-input-len "$CASE_INPUT_TOKENS" \\
              --random-output-len "$CASE_OUTPUT_TOKENS" \\
              --request-rate "$CASE_RPS" \\
              --num-prompts "$CASE_NUM_PROMPTS" \\
              --save-result \\
              --result-filename "$CASE_RESULT" \
              >"$CASE_STDOUT_LOG" 2>"$CASE_STDERR_LOG"
            CASE_EXIT_CODE=$?
            echo "CASE_WINDOW $CASE_NAME end $(date -u +%FT%T.%3NZ)"
            set -e
            echo "__VLLM_CASE_JSON_BEGIN__ \${CASE_NAME} \${CASE_RPS} \${CASE_INPUT_TOKENS} \${CASE_OUTPUT_TOKENS} \${CASE_NUM_PROMPTS}"
            if [ "$CASE_EXIT_CODE" -eq 0 ] && [ -s "$CASE_RESULT" ]; then
              cat "$CASE_RESULT"
            else
              CASE_DURATION_SECONDS=$(($(date +%s) - CASE_START_SECONDS))
              SAFE_CASE_EXIT_CODE=\${CASE_EXIT_CODE:-1}
              SAFE_CASE_DURATION_SECONDS=\${CASE_DURATION_SECONDS:-0}
              SAFE_CASE_NUM_PROMPTS=\${CASE_NUM_PROMPTS:-0}
              SAFE_CASE_RPS=\${CASE_RPS:-0}
              printf '{"error":"benchmark_failed_or_timeout","exit_code":%s,"duration":%s,"completed":0,"failed":%s,"request_rate":%s,"request_throughput":0,"p99_ttft_ms":null,"stdout_log":"%s","stderr_log":"%s"}\\n' \
                "$SAFE_CASE_EXIT_CODE" "$SAFE_CASE_DURATION_SECONDS" "$SAFE_CASE_NUM_PROMPTS" "$SAFE_CASE_RPS" "$CASE_STDOUT_LOG" "$CASE_STDERR_LOG"
            fi
            printf '\\n__VLLM_CASE_JSON_END__\\n'
            if [ "$CASE_EXIT_CODE" -ne 0 ]; then
              echo "vllm bench failed for \${CASE_NAME} with exit code $CASE_EXIT_CODE; printing stderr/stdout tails for diagnosis."
              if [ -s "$CASE_STDERR_LOG" ]; then
                echo "__VLLM_CASE_STDERR_BEGIN__ \${CASE_NAME}"
                tail -n 200 "$CASE_STDERR_LOG"
                echo "__VLLM_CASE_STDERR_END__ \${CASE_NAME}"
              else
                echo "No stderr captured for \${CASE_NAME}."
              fi
              if [ -s "$CASE_STDOUT_LOG" ]; then
                echo "__VLLM_CASE_STDOUT_BEGIN__ \${CASE_NAME}"
                tail -n 120 "$CASE_STDOUT_LOG"
                echo "__VLLM_CASE_STDOUT_END__ \${CASE_NAME}"
              else
                echo "No stdout captured for \${CASE_NAME}."
              fi
              echo "Stopping RPS sweep after \${CASE_NAME}; benchmark failed or timed out with exit code $CASE_EXIT_CODE."
              break
            fi
          done
EOF
set -x

MAX_WAIT_SECONDS=$((120 * 60))
SLEEP_SECONDS=30
ELAPSED_SECONDS=0
while true; do
  BENCH_JOB_JSON=$(kubectl get job/vllm-bench --namespace="${NAMESPACE}" -o json)
  SUCCEEDED=$(echo "$BENCH_JOB_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",{}).get("succeeded",0) or 0)')
  FAILED=$(echo "$BENCH_JOB_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",{}).get("failed",0) or 0)')
  ACTIVE=$(echo "$BENCH_JOB_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",{}).get("active",0) or 0)')
  echo "vllm-bench status: active=$ACTIVE succeeded=$SUCCEEDED failed=$FAILED elapsed=$ELAPSED_SECONDS sec"

  if [ "$SUCCEEDED" -ge 1 ]; then
    break
  fi

  if [ "$FAILED" -ge 1 ]; then
    echo "vllm-bench job failed before completion."
    kubectl get job/vllm-bench --namespace="${NAMESPACE}" -o yaml || true
    kubectl get pods --namespace="${NAMESPACE}" -l job-name=vllm-bench -o wide || true
    for P in $(kubectl get pods --namespace="${NAMESPACE}" -l job-name=vllm-bench -o jsonpath='{.items[*].metadata.name}'); do
      kubectl describe pod --namespace="${NAMESPACE}" "$P" || true
      kubectl logs --namespace="${NAMESPACE}" "$P" --all-containers=true --tail=500 || true
    done
    exit 1
  fi

  if [ "$ELAPSED_SECONDS" -ge "$MAX_WAIT_SECONDS" ]; then
    echo "Timed out waiting for vllm-bench to complete."
    kubectl get job/vllm-bench --namespace="${NAMESPACE}" -o yaml || true
    kubectl get pods --namespace="${NAMESPACE}" -l job-name=vllm-bench -o wide || true
    for P in $(kubectl get pods --namespace="${NAMESPACE}" -l job-name=vllm-bench -o jsonpath='{.items[*].metadata.name}'); do
      kubectl describe pod --namespace="${NAMESPACE}" "$P" || true
      kubectl logs --namespace="${NAMESPACE}" "$P" --all-containers=true --tail=500 || true
    done
    exit 1
  fi

  sleep "$SLEEP_SECONDS"
  ELAPSED_SECONDS=$((ELAPSED_SECONDS + SLEEP_SECONDS))
done

END_SECONDS=$(date +%s)
DURATION_SECONDS=$((END_SECONDS - START_SECONDS))

BENCH_POD=$(kubectl get pod --namespace="${NAMESPACE}" -l job-name=vllm-bench -o jsonpath='{.items[0].metadata.name}')
if [ -z "$BENCH_POD" ]; then
  echo "No pod found for completed vllm-bench job."
  kubectl get pods --namespace="${NAMESPACE}" -l job-name=vllm-bench -o wide || true
  exit 1
fi
HOST_CASE_LOG_ROOT="/tmp/vllm-bench-case-logs"
mkdir -p "$HOST_CASE_LOG_ROOT"
if [ -n "$BENCH_POD" ]; then
  if kubectl cp "${NAMESPACE}/$BENCH_POD:/tmp/vllm-bench-case-logs" "$HOST_CASE_LOG_ROOT" 2>/tmp/vllm-bench-kubectl-cp.err; then
    COPIED_CASE_LOG_DIR="$HOST_CASE_LOG_ROOT/vllm-bench-case-logs"
    if [ -d "$COPIED_CASE_LOG_DIR" ]; then
      echo "Exported per-case vLLM logs to $COPIED_CASE_LOG_DIR"
      find "$COPIED_CASE_LOG_DIR" -maxdepth 1 -type f -print | sort || true
      if [ -n "$BUILD_ARTIFACTSTAGINGDIRECTORY" ]; then
        DEST_CASE_LOG_DIR="$BUILD_ARTIFACTSTAGINGDIRECTORY/vllm-bench-case-logs"
        rm -rf "$DEST_CASE_LOG_DIR"
        mkdir -p "$DEST_CASE_LOG_DIR"
        cp -r "$COPIED_CASE_LOG_DIR"/. "$DEST_CASE_LOG_DIR"/
        echo "##vso[artifact.upload containerfolder=vllm-bench-case-logs;artifactname=vllm-bench-case-logs]$DEST_CASE_LOG_DIR"
      fi
    fi
  else
    echo "Failed to copy per-case vLLM benchmark logs from benchmark pod."
    cat /tmp/vllm-bench-kubectl-cp.err || true
  fi
else
  echo "No pod found for completed vllm-bench job; skipping per-case log export."
fi
kubectl logs --namespace="${NAMESPACE}" "$BENCH_POD" | tee /tmp/vllm-bench.log
python3 kcl/gpu_cost_benchmark/scripts/parse_bench_results.py \\
  --log-file /tmp/vllm-bench.log \\
  --default-input-tokens ${INPUT_TOKENS} \\
  --default-output-tokens ${OUTPUT_TOKENS} \\
  --output /tmp/vllm-bench-results.json

TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
python3 kcl/gpu_cost_benchmark/scripts/aggregate_run_result.py \\
  --startup-metrics /tmp/startup-metrics.json \\
  --benchmark-results /tmp/vllm-bench-results.json \\
  --duration-seconds "$DURATION_SECONDS" \\
  --gpu-ready-seconds "$GPU_READY_SECONDS" \\
  --vllm-ready-seconds "$VLLM_READY_SECONDS" \\
  --model-load-seconds "$MODEL_LOAD_SECONDS" \\
  --gpu-node-count ${GPU_NODE_COUNT} \\
  --hourly-cost "${GPU_NODE_HOURLY_COST_USD}" \\
  --location "${LOCATION}" \\
  --cluster "${AIMANAGER_NAME}" \\
  --model "${AIMANAGER_MODEL_ID}" \\
  --gpu-vm-size "${GPU_VM_SIZE}" \\
  --target-duration-seconds ${TARGET_DURATION_SECONDS} \\
  --timestamp "$TIMESTAMP" \\
  --run-id "$(RUN_ID)" \\
  --run-url "$(System.TeamFoundationCollectionUri)$(System.TeamProject)/_build/results?buildId=$(Build.BuildId)" \\
  --pipeline-name "$(Build.DefinitionName)" \\
  --scenario "aimanager-qwen35-9b-cost-efficiency-rps-sweep" \\
  --runtime "vllm" \\
  --serving-mode "aimanager" \\
  --output /tmp/run-result.json

cat /tmp/run-result.json
"""

output = ap.Pipeline {
    name = "AI Inferencing Cost Efficiency Benchmark"

    trigger = ["v2"]
    pool = const.DEFAULT_POOL

    stages = [
        ap.Stage {
            stage = "benchmark_direct_aks"
            displayName = "Direct AKS benchmark"
            jobs = [job.Job {
                job = "direct_aks_qwen35_9b"
                displayName = "Direct AKS: vLLM Qwen3.5 9B benchmark"
                timeoutInMinutes = 240

                steps = [
                    common.SetRunId(),
                    common.InstallPythonDependencies(),
                    azure.Login(SERVICE_CONNECTION, SUBSCRIPTION_ID, LOCATION),
                    azure.CreateResourceGroup(
                        SERVICE_CONNECTION,
                        RESOURCE_GROUP_DIRECT,
                        LOCATION,
                        SUBSCRIPTION_ID,
                        tags = "scenario=direct-aks-vllm-qwen35-9b"),
                    azure.AzCli(
                        SERVICE_CONNECTION,
                        "Create direct AKS GPU benchmark cluster",
                        createDirectAksClusterScript),
                    azure.GetCredentials(
                        SERVICE_CONNECTION,
                        CLUSTER_DIRECT,
                        RESOURCE_GROUP_DIRECT,
                        SUBSCRIPTION_ID),
                    azure.AzCli(
                        SERVICE_CONNECTION,
                        "Deploy vLLM on direct AKS and run benchmark",
                        benchmarkDirectAksScript),
                    common.UploadResult(
                        SERVICE_CONNECTION,
                        const.DEFAULT_STORAGE_ACCOUNT,
                        const.DEFAULT_STORAGE_SUBSCRIPTION_ID,
                        const.DEFAULT_STORAGE_CONTAINER),
                    azure.DeleteResourceGroup(
                        SERVICE_CONNECTION,
                        RESOURCE_GROUP_DIRECT,
                        SUBSCRIPTION_ID)
                ]
            }]
        },
        ap.Stage {
            stage = "benchmark_aimanager"
            displayName = "AI Manager benchmark"
            jobs = [job.Job {
                job = "aimanager_qwen35_9b"
                displayName = "AI Manager: Qwen3.5 9B benchmark"
                timeoutInMinutes = 300

                steps = [
                    common.SetRunId(),
                    common.InstallPythonDependencies(),
                    azure.Login(SERVICE_CONNECTION, SUBSCRIPTION_ID, LOCATION),
                    azure.CreateResourceGroup(
                        SERVICE_CONNECTION,
                        RESOURCE_GROUP_AIM,
                        LOCATION,
                        SUBSCRIPTION_ID,
                        tags = "scenario=aimanager-vllm-qwen35-9b"),
                    azure.AzCli(
                        SERVICE_CONNECTION,
                        "Create standard AKS cluster and attach AI Manager",
                        createAimanagerClusterScript),
                    azure.GetCredentials(
                        SERVICE_CONNECTION,
                        CLUSTER_AIM,
                        RESOURCE_GROUP_AIM,
                        SUBSCRIPTION_ID),
                    azure.AzCli(
                        SERVICE_CONNECTION,
                        "Deploy AI Manager model and run benchmark",
                        benchmarkAimanagerScript),
                    common.UploadResult(
                        SERVICE_CONNECTION,
                        const.DEFAULT_STORAGE_ACCOUNT,
                        const.DEFAULT_STORAGE_SUBSCRIPTION_ID,
                        const.DEFAULT_STORAGE_CONTAINER),
                    azure.DeleteResourceGroup(
                        SERVICE_CONNECTION,
                        RESOURCE_GROUP_AIM,
                        SUBSCRIPTION_ID)
                ]
            }]
        }
    ]
}
