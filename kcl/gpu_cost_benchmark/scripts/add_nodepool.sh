#!/usr/bin/env bash
set -eu

err=$(mktemp)
trap 'rm -f "$err"' EXIT
delay=15
for ((attempt=1; attempt<=10; attempt++)); do
  if az aks nodepool add "$@" 2>"$err"; then
    cat "$err" >&2
    exit 0
  else
    status=$?
  fi
  cat "$err" >&2
  if (( attempt == 10 )) ||
     ! grep -Fq 'OperationNotAllowed' "$err" ||
     ! grep -Eiq 'in[- ]progress .*operation|operation .*in[- ]progress' "$err"; then
    exit "$status"
  fi
  echo "Node pool add attempt $attempt blocked by an active AKS operation; retrying in ${delay}s." >&2
  sleep "$delay"
  delay=$((delay < 60 ? delay * 2 : 60))
done
