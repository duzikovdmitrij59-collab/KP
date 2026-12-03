#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ "$(hostname)" != mgr01 || "$(uname -m)" != aarch64 ]]; then
  echo 'Run this script on the Ubuntu arm64 manager mgr01.' >&2
  exit 1
fi
sudo -v
if [[ "$(sudo docker info --format '{{.Swarm.ControlAvailable}}')" != true ]]; then
  echo 'mgr01 must already be a Swarm manager.' >&2
  exit 1
fi
if sudo docker service inspect swarm-web-test >/dev/null 2>&1; then
  sudo docker service rm swarm-web-test
fi
python3 tools/configure_swarm.py
sudo docker stack config -c stack.yaml -c monitoring.yaml >/dev/null
echo 'Building the arm64 application image. Python packages are bundled locally.'
sudo docker build --platform linux/arm64 -t vm-pattern:swarm34 .
sudo docker image inspect vm-pattern:swarm34 --format '{{.Id}}' > results/application-image-id.txt
echo 'Validating Prometheus configuration and alert expressions.'
sudo docker run --rm --entrypoint /bin/promtool \
  -v "$PWD/monitoring:/etc/prometheus:ro" \
  prom/prometheus:v3.16.0 check config /etc/prometheus/prometheus.yml
echo 'Saving the image for transfer to both workers.'
sudo docker save vm-pattern:swarm34 | gzip > vm-pattern-swarm34.tar.gz
if sudo docker network inspect swarm-test >/dev/null 2>&1; then
  sudo docker network rm swarm-test >/dev/null 2>&1 || true
fi
echo 'Ready: vm-pattern-swarm34.tar.gz. Load the same archive on wrk01 and wrk02 before deployment.'
