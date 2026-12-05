from pathlib import Path
import json
import statistics
import subprocess
import argparse
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib import font_manager

parser = argparse.ArgumentParser(description='Графики по локальным числовым данным опыта')
parser.add_argument('measurements', type=Path)
parser.add_argument('--output-dir', type=Path, default=Path('availability_figures'))
args = parser.parse_args()
OUT = args.output_dir
OUT.mkdir(parents=True, exist_ok=True)
data = json.loads(args.measurements.read_text())
try:
    font_manager.fontManager.addfont(subprocess.check_output(
        ['fc-match', '-f', '%{file}', 'Liberation Serif'], text=True).strip())
    family = 'Liberation Serif'
except (OSError, subprocess.SubprocessError):
    family = 'DejaVu Serif'
plt.rcParams.update({'font.family': family, 'font.size': 12,
                     'axes.labelsize': 12, 'axes.titlesize': 13,
                     'svg.fonttype': 'none', 'axes.spines.top': False,
                     'axes.spines.right': False})
colors = ['#333333', '#246399']
mode_labels = ['Без паттерна', 'С паттерном']
labels = [mode_labels[i] + ': ВМ с нагрузкой — ' + str(p['load_vm_count'])
          for i, p in enumerate(data['phases'])]
fig, axes = plt.subplots(2, 1, figsize=(7.1, 5.3), sharex=True, sharey=True)
for i, (phase, ax) in enumerate(zip(data['phases'], axes)):
    samples = phase['host_cpu_samples']
    xs = [r['offset_seconds'] for r in samples]
    ys = [r['cpu_busy_percent'] for r in samples]
    mean = statistics.mean(ys)
    ax.plot(xs, ys, color=colors[i], marker='o', markersize=3, linewidth=1.5)
    ax.hlines(mean, 0, phase['observation_window_seconds'], color=colors[i],
              linestyle='--', linewidth=1,
              label=f'Среднее: {mean:.1f} %'.replace('.', ','))
    ax.set_title(labels[i], loc='left', pad=7)
    ax.set_ylabel('CPU Mac, %')
    ax.set_ylim(0, 105)
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_xlim(0, 95)
    ax.grid(axis='both', alpha=.2)
    ax.legend(loc='lower left', frameon=False)
axes[-1].set_xlabel('Время от начала окна наблюдения, с')
fig.tight_layout(h_pad=1.6)
fig.savefig(OUT / 'CPU_Mac.svg', bbox_inches='tight', facecolor='white')
plt.close(fig)

protected = data['phases'][1]
latencies = [r['latency_ms'] for r in protected['probes']]
assert latencies and all(r['within_deadline'] for r in protected['probes'])
count = len(latencies)
fig, axes = plt.subplots(2, 1, figsize=(7.1, 5.9),
                         gridspec_kw={'height_ratios': [1, 1.35]})
ax = axes[0]
fractions = [100*p['within_2s']/len(p['probes']) for p in data['phases']]
ax.barh([1, 0], fractions, color=colors, height=.42, edgecolor='black', linewidth=.6)
ax.set_yticks([1, 0], ['Без паттерна', 'С паттерном'])
ax.set_xlim(0, 112)
ax.set_xticks([0, 25, 50, 75, 100])
for i, p in enumerate(data['phases']):
    label = str(p['within_2s']) + '/' + str(len(p['probes']))
    ax.text(fractions[i]+2, 1-i, label, va='center', color='#222')
ax.set_xlabel('Доля операций, подтверждённых за 2 с, %')
ax.grid(axis='x', alpha=.2)
ax.set_axisbelow(True)
ax = axes[1]
ax.bar(range(1, count+1), latencies, color=colors[1], width=.63,
       edgecolor='black', linewidth=.45)
ax.axhline(data['deadline_ms'], color='#333', linestyle='--', linewidth=1,
           label='Порог 2000 мс')
ax.set_xticks(range(1, count+1))
ax.set_ylim(0, 2300)
ax.set_xlabel('Номер контрольной операции с паттерном')
ax.set_ylabel('Время от планового начала, мс')
ax.legend(loc='upper right', frameon=False)
ax.grid(axis='y', alpha=.2)
ax.set_axisbelow(True)
fig.tight_layout(h_pad=1.4)
fig.savefig(OUT / 'VS_Code.svg', bbox_inches='tight', facecolor='white')
plt.close(fig)
