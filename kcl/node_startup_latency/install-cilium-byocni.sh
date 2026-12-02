#!/usr/bin/env bash
# Installs Cilium on a BYOCNI (--network-plugin none) cluster from ACN's integration test
# manifests, as the v1 BYOCNI scenario did, with pinned versions.
# Usage: install-cilium-byocni.sh <ACN release tag> <Cilium image tag>
set -euo pipefail

acn_tag=$1
cilium_image_tag=$2
manifests=test/integration/manifests/cilium/v1.19

acn_dir=$(mktemp -d)
git clone --quiet --depth 1 --branch "$acn_tag" https://github.com/Azure/azure-container-networking "$acn_dir"
cd "$acn_dir"

export CILIUM_IMAGE_REGISTRY=mcr.microsoft.com/containernetworking
export CILIUM_VERSION_TAG=$cilium_image_tag

apply_template() {
  # shellcheck disable=SC2016 # envsubst takes the variable names literally.
  envsubst '${CILIUM_VERSION_TAG},${CILIUM_IMAGE_REGISTRY}' < "$1" | kubectl apply -f -
}

kubectl apply -f "$manifests/cilium-config/cilium-config.yaml"
# The manifests target Azure CNI powered by Cilium. Without Azure CNI: keep kube-proxy
# (no kube-proxy replacement), let the Cilium operator allocate pod CIDRs (cluster-pool
# IPAM), and have the agent write the CNI conflist once it's ready.
kubectl -n kube-system patch configmap cilium-config --type merge -p '{"data": {
  "kube-proxy-replacement": "false",
  "kube-proxy-replacement-healthz-bind-address": "",
  "write-cni-conf-when-ready": "/host/etc/cni/net.d/05-cilium.conflist",
  "cni-exclusive": "true",
  "cni-log-file": "/var/run/cilium/cilium-cni.log",
  "ipam": "cluster-pool",
  "cluster-pool-ipv4-cidr": "10.244.0.0/16",
  "cluster-pool-ipv4-mask-size": "24"
}}'
kubectl apply -f "$manifests/cilium-operator/files"
kubectl apply -f "$manifests/cilium-agent/files"
# The operator creates the Cilium CRDs when it starts.
apply_template "$manifests/cilium-operator/templates/deployment.yaml"
# One replica, as in the v1 BYOCNI scenario.
kubectl -n kube-system scale deployment/cilium-operator --replicas=1
apply_template "$manifests/cilium-agent/templates/daemonset.yaml"

cd /
rm -rf "$acn_dir"

kubectl -n kube-system rollout status deployment/cilium-operator --timeout=10m
kubectl -n kube-system rollout status daemonset/cilium --timeout=10m
kubectl wait --for=condition=Ready node --all --timeout=10m
kubectl get nodes -o wide
