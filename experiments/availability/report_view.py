import html
import json
from pathlib import Path
from evidence_review import phase_evidence_ok,POLICY


def esc(value):return html.escape(str(value))


def host_svg(folder,phase):
    name=phase.get('host_metrics_file','host_metrics.jsonl')
    if Path(name).name!=name:raise ValueError('Invalid host metrics filename')
    path = folder/name
    if not path.exists():return ''
    start,end = phase['load_window_start_monotonic'],phase['load_window_end_monotonic']
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    rows = [r for r in rows if start<=r.get('monotonic',-1)<=end and r.get('cpu_busy_percent') is not None]
    if not rows:return '<p>Нет выборок CPU Mac в окне измерения.</p>'
    points = ' '.join(f'{55+620*(r["monotonic"]-start)/(end-start):.1f},{220-1.6*r["cpu_busy_percent"]:.1f}' for r in rows)
    grid = ''.join(f'<path d="M55 {220-1.6*y}H675" stroke="#ddd"/><text x="45" y="{224-1.6*y}" text-anchor="end">{y}%</text>' for y in (0,25,50,75,100))
    label = 'Без паттерна' if phase['condition']=='without_pattern' else 'С паттерном'
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 280" role="img"><style>text{{font:14px Arial;fill:#222}}</style><rect width="720" height="280" fill="white"/><text x="55" y="30">{label}: CPU всего Mac в окне наблюдения VS Code</text>{grid}<polyline points="{points}" fill="none" stroke="#1766b1" stroke-width="2"/><text x="55" y="250">0 с</text><text x="675" y="250" text-anchor="end">{end-start:.0f} с</text></svg>'


def write_report(folder,report):
    folder = Path(folder)
    rows = []
    for phase in report['phases']:
        v = phase.get('vscode',{})
        label = 'Без паттерна' if phase['condition']=='without_pattern' else 'С паттерном'
        n = len(phase.get('load_evidence',[]))
        p95 = f"{v['p95_ms']:.1f}" if v.get('p95_ms') is not None else '—'
        row = [label,n,str(v.get('within_2s','—'))+'/12',v.get('availability_percent','—'),p95,
               ('интервальные счётчики' if phase.get('load_policy')==POLICY else 'да') if phase_evidence_ok(phase) else 'не подтверждено']
        rows.append(row)
    conclusion = report.get('comparison',{}).get('conclusion','Сравнение не завершено. Сохранены диагностические файлы; вывод об эффекте защиты не сделан.')
    text = ['# Проверка доступности VS Code','',
            '| Режим | ВМ с нагрузкой | Операции ≤2 с | Доля, % | p95 завершённых, мс | Нагрузка подтверждена |',
            '|---|---:|---:|---:|---:|---|']
    text += ['| '+' | '.join(map(str,row))+' |' for row in rows]
    design='В каждом режиме проверяются 12 операций за 60 секунд с порогом 2 секунды. Перед созданием дополнительных ВМ редактор выполняет две пробные операции. Результаты относятся к данным измерениям на этом стенде.'
    text += ['',conclusion,'',design,
             '',
             'Протокол vscode-open-edit-save-v2: редактор и расширение проходят две пробные операции до создания дополнительных ВМ. После подготовки нагрузки контроллер выдаёт сигнал начала. Измеряется отклик уже работающего редактора. Задержка реакции расширения на этот сигнал входит в запланированные сроки; запуск VS Code до нагрузки учитывается отдельно. Старые незавершённые запуски не включаются в сравнение.',
             '',
             'Одинаковая заявка: 1 vCPU, 512 МиБ RAM, диск 4 ГиБ. В каждом госте выделено 192 МиБ tmpfs и запущен непрерывный расчёт SHA-256. Без паттерна пять заявок идут напрямую к адаптеру UTM. С паттерном те же пять заявок проходят СД и СР; квота — одна новая ВМ. Это сравнение двух путей создания ВМ на одном Mac.',
             '',
             'Проверяемая операция VS Code: открыть файл, показать его, изменить первую строку, сохранить и сверить всё содержимое файла с ожидаемым. Порог 2 секунды задан до запуска и одинаков в обеих фазах. Ошибки, пропущенные сроки и тайм-ауты входят в знаменатель. p95 считается только по операциям с измеренной длительностью и оценивается вместе с долей своевременных операций.',
             '',
             'Окно нагрузки заканчивается по короткому подтверждению завершения наблюдения от Windows. Гостевые сообщения должны охватывать весь этот интервал. После этого нагрузка останавливается; упаковка и передача ZIP идут отдельно. График CPU относится ко всему физическому Mac. free/inactive/compressor в host_metrics.jsonl — отдельные счётчики памяти macOS; свободная память не названа доступной. Гостевые измерения находятся в guest_metrics.jsonl. Исходные архивы VS Code сохраняются внутри общего архива по мере получения. Полное сравнение требует двух архивов и подтверждения нагрузки для обоих режимов.',
             '',
             'Протоколы SR до сброса и перед очисткой сохранены отдельно. После опыта восстанавливаются прежние квоты, пауза работника и конфигурация СВ. Ранее выполненные лабораторные заявки сохраняются в JSON-снимке, а не вставляются обратно в таблицы БД.']
    text += ['', 'Проверка нагрузки: гостевые отсчёты должны охватывать окно наблюдения, содержать не менее пяти выборок, согласованные возрастающие накопительные счётчики CPU и файл 192 МиБ во всех выборках. Средняя занятость CPU по разности счётчиков каждого наблюдаемого интервала должна быть не ниже 70%. Интервалы доставки по сети записываются отдельно; превышение 12 секунд само по себе не означает остановку вычислительного цикла. Эта методика подтверждает интервальные средние и память в моменты выборок, а не непрерывную мгновенную загрузку.', '']
    if report.get('recovery'):text += ['Исходные данные первой серии: baseline_source.zip.','']
    if report.get('comparison_blocked_reason'):text += ['Сопоставление ограничено: '+report['comparison_blocked_reason'],'']
    if report.get('error'):text += ['', 'Ошибка: '+report['error']]
    if report.get('cleanup_error'):text += ['', 'Очистка не завершена: '+report['cleanup_error']]
    (folder/'Итог.txt').write_text('\n'.join(text)+'\n')
    headings = ['Режим','ВМ с нагрузкой','≤2 с','Доля, %','p95, мс','Нагрузка подтверждена']
    table = '<table><tr>'+''.join('<th>'+esc(x)+'</th>' for x in headings)+'</tr>'
    table += ''.join('<tr>'+''.join('<td>'+esc(x)+'</td>' for x in row)+'</tr>' for row in rows)+'</table>'
    graphs = ''
    for phase in report['phases']:
        svg = host_svg(folder,phase)
        if svg.startswith('<svg'):
            filename = phase['condition']+'_host_cpu.svg';(folder/filename).write_text(svg)
            graphs += svg
    body = '<h1>Проверка доступности VS Code</h1>'+table+'<p>'+esc(conclusion)+'</p>'+graphs
    body += '<p>'+esc(design)+'</p>'
    body += '<p>12 операций по 5 секунд на режим; порог 2 секунды. p95 — среди завершённых операций. Нагрузка проверяется по интервальным средним CPU и памяти в моменты выборок. CPU на графике: весь Mac; упаковка архива идёт после снятия нагрузки.</p>'
    body += '<p>Методика и ограничения: Итог.txt. Неудачный или неполный замер не считается подтверждением защиты.</p>'
    (folder/'Результат.html').write_text('<!doctype html><html lang="ru"><meta charset="utf-8"><title>Проверка VS Code</title><style>body{font:18px Arial;max-width:1000px;margin:40px auto;padding:16px;color:#222}table{border-collapse:collapse;width:100%}td,th{border:1px solid #ccc;padding:12px;text-align:left}svg{max-width:100%;margin-top:24px}p{line-height:1.5}</style>'+body+'</html>')
