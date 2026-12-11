#!/usr/bin/env bash
# Installs Cilium on a BYOCNI (--network-plugin none) cluster from ACN's integration test
# manifests, with pinned versions, then checks that pods on different nodes can reach
# each other.
# Usage: install-cilium-byocni.sh <ACN release tag> <Cilium image tag> <test image>
set -euo pipefail

acn_tag=$1
cilium_image_tag=$2
test_image=$3

acn_dir=$(mktemp -d)
server=cilium-connectivity-server
client=cilium-connectivity-client
cleanup() {
  rm -rf "$acn_dir"
  kubectl delete pod "$server" "$client" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Only the Cilium manifests, not the whole repository.
git -c advice.detachedHead=false clone --quiet --depth 1 --filter=blob:none --sparse \
  --branch "$acn_tag" https://github.com/Azure/azure-container-networking "$acn_dir"
git -C "$acn_dir" sparse-checkout set test/integration/manifests/cilium/v1.19
manifests=$acn_dir/test/integration/manifests/cilium/v1.19

export CILIUM_IMAGE_REGISTRY=mcr.microsoft.com/containernetworking
export CILIUM_VERSION_TAG=$cilium_image_tag

apply_template() {
  # shellcheck disable=SC2016 # envsubst takes the variable names literally.
  envsubst '${CILIUM_VERSION_TAG},${CILIUM_IMAGE_REGISTRY}' < "$1" | kubectl apply -f -
}

kubectl apply -f "$manifests/cilium-config/cilium-config.yaml"
# The manifests target Azure CNI powered by Cilium, where Azure routes pod IPs natively.
# Without Azure CNI, configure Cilium as for AKS BYOCNI: keep kube-proxy (no kube-proxy
# replacement), let the Cilium operator allocate pod CIDRs (cluster-pool IPAM), carry
# pod traffic between nodes in a VXLAN tunnel because Azure can't route those CIDRs,
# masquerade pod traffic leaving the cluster, and have the agent write the CNI conflist
# once it's ready. null removes Azure-specific settings so Cilium's defaults apply: the
# fixed link-local router IP is the same on every node, so it can't be used with a tunnel.
kubectl -n kube-system patch configmap cilium-config --type merge -p '{"data": {
  "kube-proxy-replacement": "false",
  "kube-proxy-replacement-healthz-bind-address": "",
  "write-cni-conf-when-ready": "/host/etc/cni/net.d/05-cilium.conflist",
  "cni-exclusive": "true",
  "cni-log-file": "/var/run/cilium/cilium-cni.log",
  "ipam": "cluster-pool",
  "cluster-pool-ipv4-cidr": "10.244.0.0/16",
  "cluster-pool-ipv4-mask-size": "24",
  "routing-mode": "tunnel",
  "tunnel-protocol": "vxlan",
  "enable-ipv4-masquerade": "true",
  "enable-endpoint-routes": null,
  "local-router-ipv4": null
}}'
kubectl apply -f "$manifests/cilium-operator/files"
kubectl apply -f "$manifests/cilium-agent/files"
# The operator creates the Cilium CRDs when it starts.
apply_template "$manifests/cilium-operator/templates/deployment.yaml"
# One replica is enough for these small clusters.
kubectl -n kube-system scale deployment/cilium-operator --replicas=1
apply_template "$manifests/cilium-agent/templates/daemonset.yaml"

kubectl -n kube-system rollout status deployment/cilium-operator --timeout=10m
kubectl -n kube-system rollout status daemonset/cilium --timeout=10m
kubectl wait --for=condition=Ready node --all --timeout=10m
kubectl get nodes -o wide

# Cross-node pod connectivity: Node Ready alone doesn't prove that pod traffic is routed
# between nodes. nodeName places one pod on each of two nodes, bypassing the system
# pool's NoSchedule taint.
read -r -a nodes <<< "$(kubectl get nodes -o jsonpath='{.items[*].metadata.name}')"
if [ "${#nodes[@]}" -lt 2 ]; then
  echo "FAILED CROSS-NODE CHECK: need 2 nodes, found ${#nodes[@]}"
  exit 1
fi
kubectl apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: $server
spec:
  nodeName: ${nodes[0]}
  containers:
    - name: web
      image: $test_image
      command: ["sh", "-c", "mkdir -p /www && echo pong > /www/ping && httpd -f -p 8080 -h /www"]
---
apiVersion: v1
kind: Pod
metadata:
  name: $client
spec:
  nodeName: ${nodes[1]}
  containers:
    - name: client
      image: $test_image
      command: ["sleep", "600"]
EOF
kubectl wait --for=condition=Ready pod/"$server" pod/"$client" --timeout=2m
server_ip=$(kubectl get pod "$server" -o jsonpath='{.status.podIP}')
response=$(kubectl exec "$client" -- wget -T 10 -t 1 -qO- "http://$server_ip:8080/ping" || true)
if [ "$response" != "pong" ]; then
  echo "FAILED CROSS-NODE CHECK: pod on ${nodes[1]} couldn't reach pod $server_ip on ${nodes[0]} (got '$response')"
  exit 1
fi
echo "Cross-node pod connectivity OK: ${nodes[1]} -> $server_ip on ${nodes[0]}"
