import argparse
import json
import math
from pathlib import Path


def cpu_windows(folder, seconds=60):
    folder = Path(folder)
    report = json.loads((folder / 'experiment.json').read_text())
    if seconds <= 0:
        raise ValueError('Observation window must be positive')
    result = []
    for phase in report['phases']:
        start = phase['load_window_start_monotonic']
        end = start + seconds
        if end > phase['load_window_end_monotonic']:
            raise ValueError('The recorded observation is shorter than the window')
        name = phase.get('host_metrics_file', 'host_metrics.jsonl')
        if (phase['condition'] == 'without_pattern'
                and 'host_metrics_file' not in phase
                and (folder / 'baseline_host_metrics.jsonl').is_file()):
            name = 'baseline_host_metrics.jsonl'
        if Path(name).name != name:
            raise ValueError('Invalid host metrics filename')
        samples = []
        for line in (folder / name).read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            at = row['monotonic']
            if not start <= at < end:
                continue
            value = row.get('cpu_busy_percent')
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError('Invalid CPU sample inside the window')
            samples.append({'offset_seconds': at-start, 'cpu_busy_percent': value})
        if not samples:
            raise ValueError('No CPU samples inside the window')
        if any(a['offset_seconds'] >= b['offset_seconds'] for a, b in zip(samples, samples[1:])):
            raise ValueError('CPU samples must have increasing timestamps')
        mean = sum(row['cpu_busy_percent'] for row in samples) / len(samples)
        result.append({'condition': phase['condition'], 'window_seconds': seconds,
                       'sample_count': len(samples), 'mean_cpu_percent': mean,
                       'samples': samples})
    return {'window_seconds': seconds, 'phases': result}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='CPU Mac over equal observation windows')
    parser.add_argument('folder', type=Path)
    parser.add_argument('--seconds', type=float, default=60)
    args = parser.parse_args()
    print(json.dumps(cpu_windows(args.folder, args.seconds), ensure_ascii=False, indent=2))
