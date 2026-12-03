#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "$(hostname)" == mgr01 ]] || { echo 'Run on mgr01.' >&2; exit 1; }
for path in tools/check_swarm.py tools/load_swarm.py tools/export_swarm_metrics.py secrets/database_url; do
  [[ -f "$path" ]] || { echo 'Existing v34 project and the load-test supplement are required.' >&2; exit 1; }
done
mkdir -p results
exec 9>results/.load.lock
flock -n 9 || { echo 'A load or baseline run is already active.' >&2; exit 1; }
for role in sd sr sv; do
  count="$(sudo docker service inspect "pattern_$role" --format '{{.Spec.Mode.Replicated.Replicas}}')"
  [[ "$count" == 2 ]] || { echo 'Keep SD, SR and SV at two replicas for this comparison.' >&2; exit 1; }
done
guard="$(sudo docker service inspect pattern_sr --format '{{range .Spec.TaskTemplate.ContainerSpec.Env}}{{if eq . "ALLOW_UNSAFE_BASELINE=false"}}false{{end}}{{end}}')"
[[ "$guard" == false ]] || { echo 'Baseline guard is not at its normal false value; inspect or recover the previous run first.' >&2; exit 1; }
result_dir="$(mktemp -d "$PWD/results/baseline_$(date -u +%Y%m%dT%H%M%SZ)_XXXXXX")"
date -u +%Y-%m-%dT%H:%M:%SZ >"$result_dir/log_start_utc.txt"
echo "RESULTS: $result_dir"
printf '%s\n' "$guard" >"$result_dir/baseline_guard_before.txt"
runner=(sudo docker run --rm --user "$(id -u):$(id -g)" --network pattern_app
  -v "$PWD/secrets:/run/secrets:ro" -v "$PWD/tools:/app/tools:ro" -v "$result_dir:/results"
  vm-pattern:swarm34 python -u tools/compare_baseline.py --results /results --expected-replicas 2)
"${runner[@]}" --preflight-only
sudo docker node ls >"$result_dir/nodes_before.txt"
sudo docker stack services pattern >"$result_dir/services_before.txt"
sudo docker stack ps pattern --no-trunc >"$result_dir/tasks_before.txt"

cleanup() {
  initial_status="$1"
  trap - EXIT INT TERM
  cleanup_status=0
  "${runner[@]}" --restore-only || cleanup_status=1
  timeout 180s sudo docker service update --no-resolve-image --detach=false \
    --env-add ALLOW_UNSAFE_BASELINE=false pattern_sr || cleanup_status=1
  sudo docker service inspect pattern_sr --format '{{range .Spec.TaskTemplate.ContainerSpec.Env}}{{if eq . "ALLOW_UNSAFE_BASELINE=false"}}false{{end}}{{end}}' >"$result_dir/baseline_guard_after.txt" || cleanup_status=1
  [[ "$(cat "$result_dir/baseline_guard_after.txt")" == false ]] || cleanup_status=1
  sudo docker stack services pattern >"$result_dir/services_after.txt" || true
  sudo docker stack ps pattern --no-trunc >"$result_dir/tasks_after.txt" || true
  for role in sd sr sv model-api; do
    sudo docker service logs --timestamps --since "$(cat "$result_dir/log_start_utc.txt")" \
      "pattern_$role" >"$result_dir/$role.log" 2>&1 || true
  done
  metrics_status=0
  if [[ -f "$result_dir/baseline_results.json" ]]; then
    python3 tools/export_baseline_metrics.py --results "$result_dir" || metrics_status=$?
  fi
  if [[ "$cleanup_status" -ne 0 ]]; then
    echo 'RESTORATION NEEDS ATTENTION. Keep this directory and run the documented recovery commands.' >&2
    exit 3
  fi
  if [[ "$initial_status" -ne 0 ]]; then
    echo "COMPARISON INCOMPLETE; protected controls restored. RESULTS: $result_dir" >&2
    exit "$initial_status"
  fi
  if [[ "$metrics_status" -ne 0 ]]; then
    echo "Comparison saved; retry only the metrics export for $result_dir" >&2
    exit "$metrics_status"
  fi
  echo "COMPLETE: $result_dir"
  echo 'Protected mode and the normal baseline guard are restored.'
}
trap 'cleanup $?' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
timeout 180s sudo docker service update --no-resolve-image --detach=false \
  --env-add ALLOW_UNSAFE_BASELINE=true pattern_sr
sudo docker service inspect pattern_sr --format '{{range .Spec.TaskTemplate.ContainerSpec.Env}}{{if eq . "ALLOW_UNSAFE_BASELINE=true"}}true{{end}}{{end}}' >"$result_dir/baseline_guard_during.txt"
[[ "$(cat "$result_dir/baseline_guard_during.txt")" == true ]] || { echo 'The baseline guard was not enabled as requested.' >&2; exit 1; }
"${runner[@]}" "$@"
