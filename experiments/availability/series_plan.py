import hashlib
import json

PROTOCOL = 'cw-vscode-availability-series-v1'


def make_plan(first='without_pattern'):
    if first not in ('without_pattern', 'protected'):
        raise ValueError('Unknown first condition')
    other = 'protected' if first == 'without_pattern' else 'without_pattern'
    phases = [{'key': 'control', 'kind': 'control', 'condition': 'without_pattern',
               'repeat': 0, 'vm_count': 0, 'label': 'Контроль: без дополнительных ВМ'}]
    for repeat in range(1, 4):
        order = (first, other) if repeat % 2 else (other, first)
        for condition in order:
            phases.append({'key': f'r{repeat}_{condition}', 'kind': 'comparison',
                           'condition': condition, 'repeat': repeat,
                           'vm_count': 1 if condition == 'protected' else 5,
                           'label': f'Повтор {repeat}/3: ' + ('с паттерном' if condition == 'protected' else 'без паттерна')})
    phases.append({'key': 'intermediate', 'kind': 'intermediate', 'condition': 'without_pattern',
                   'repeat': 0, 'vm_count': 3, 'label': 'Дополнительная точка: три нагруженные ВМ'})
    return {'protocol': PROTOCOL, 'first_condition': first, 'phases': phases,
            'probes_per_phase': 12, 'period_ms': 5000, 'deadline_ms': 2000,
            'window_seconds': 60, 'cooldown_seconds': 20, 'requests_per_comparison': 5,
            'vm': {'vm_count': 1, 'disk_bytes': 4*1024**3, 'ram_mib': 512, 'cpu_mcpu': 1000},
            'guest_load': {'memory_bytes': 192*1024**2, 'min_samples': 5,
                           'min_interval_cpu_percent': 70, 'policy': 'interval-counters-v1'},
            'host_cpu': {'window_seconds': 60, 'min_samples': 10, 'max_gap_seconds': 15,
                         'role': 'secondary metric; missing telemetry is reported, not imputed'},
            'control_required_within_2s': 12,
            'stop_on_instrument_failure': True, 'automatic_retries_of_measurements': 0,
            'scope': 'Three paired repeats, one unloaded control and one exploratory intermediate point'}


def plan_hash(plan):
    raw = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def validate_plan(plan, digest):
    if plan != make_plan(plan.get('first_condition')) or plan_hash(plan) != digest:
        raise ValueError('The preregistered series plan differs from this protocol')


def phase_id(series_id, step):
    return step['condition'] + '_' + step['key'] + '_' + series_id
