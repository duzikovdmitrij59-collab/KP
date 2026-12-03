#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p results
expected="$(sudo docker service inspect pattern_sd --format '{{.Spec.Mode.Replicated.Replicas}}')"
for name in sr sv; do
  count="$(sudo docker service inspect "pattern_$name" --format '{{.Spec.Mode.Replicated.Replicas}}')"
  [[ "$count" == "$expected" ]] || { echo 'SD, SR and SV must have equal desired replica counts.' >&2; exit 1; }
done
sudo docker run --rm --user "$(id -u):$(id -g)" \
  --network pattern_app \
  -v "$PWD/secrets:/run/secrets:ro" \
  -v "$PWD/results:/results" \
  vm-pattern:swarm34 python tools/check_swarm.py --results /results --expected-replicas "$expected" "$@"
