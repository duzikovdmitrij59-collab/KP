#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
out="results/cluster-$stamp"
mkdir -p "$out"
sudo docker version > "$out/docker-version.txt"
sudo docker node ls > "$out/nodes.txt"
sudo docker stack services pattern > "$out/services.txt"
sudo docker stack ps pattern --no-trunc > "$out/tasks.txt"
for name in sd sr sv model-api; do
  sudo docker service logs --timestamps --since 15m --tail 5000 "pattern_$name" > "$out/$name.log" 2>&1 || true
done
for image in vm-pattern:swarm34 postgres:17.12-bookworm prom/prometheus:v3.16.0 prom/node-exporter:v1.11.1 grafana/grafana:13.3.2; do
  sudo docker image inspect "$image" --format '{{.Id}} {{json .RepoTags}} {{json .RepoDigests}}' >> "$out/images.txt" 2>/dev/null || true
done
echo "Saved: $out"
