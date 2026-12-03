#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "$(hostname)" == mgr01 ]] || { echo 'Run on mgr01.' >&2; exit 1; }
[[ -f secrets/database_url ]] || { echo 'First run manager_prepare.sh.' >&2; exit 1; }
sudo docker image inspect vm-pattern:swarm34 >/dev/null
files=(-c stack.yaml -c monitoring.yaml)
case "${1:-1}" in
  1) ;;
  2) files+=(-c replicas2.yaml) ;;
  *) echo 'Use: bash tools/deploy_stack.sh 1|2' >&2; exit 1 ;;
esac
sudo docker stack config "${files[@]}" >/dev/null
sudo docker stack deploy --resolve-image never "${files[@]}" pattern
sudo docker stack services pattern
echo 'Wait for expected replicas, then run: bash tools/run_checks.sh --readiness-only'
