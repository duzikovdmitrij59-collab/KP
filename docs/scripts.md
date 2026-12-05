# Скрипты 1–64

Нумерация соответствует приложениям последней версии курсовой. В рабочих файлах сохранены строки запуска и служебные пояснения. Вариант Swarm дополнен метриками Prometheus и блокировкой инициализации БД.

| Скрипт | Название | Файл |
|---|---|---|
| 1 | Алгоритмы проверки и изменения ресурсов | [compose/pattern/resource_logic.py](../compose/pattern/resource_logic.py) |
| 2 | Общие типы сообщений и служебные функции | [compose/pattern/common.py](../compose/pattern/common.py) |
| 3 | Транзакционный учёт и резервирование | [compose/pattern/ledger.py](../compose/pattern/ledger.py) |
| 4 | Микросервис допуска СД | [compose/pattern/sd.py](../compose/pattern/sd.py) |
| 5 | Микросервис резервирования СР | [compose/pattern/sr.py](../compose/pattern/sr.py) |
| 6 | Микросервис исполнения СВ | [compose/pattern/sv.py](../compose/pattern/sv.py) |
| 7 | Модель API гипервизора | [compose/pattern/model_api.py](../compose/pattern/model_api.py) |
| 8 | Функциональная проверка Docker Compose | [compose/tools/check_compose.py](../compose/tools/check_compose.py) |
| 9 | Структура БД ресурсного учёта | [compose/pattern/schema.sql](../compose/pattern/schema.sql) |
| 10 | Настройка служебных ключей | [compose/tools/configure.py](../compose/tools/configure.py) |
| 11 | Подготовка менеджера | [swarm/tools/manager_prepare.sh](../swarm/tools/manager_prepare.sh) |
| 12 | Настройка параметров стенда | [swarm/tools/configure_swarm.py](../swarm/tools/configure_swarm.py) |
| 13 | Развёртывание сервисов | [swarm/tools/deploy_stack.sh](../swarm/tools/deploy_stack.sh) |
| 14 | Запуск функциональных проверок | [swarm/tools/run_checks.sh](../swarm/tools/run_checks.sh) |
| 15 | Проверка кластера и сценариев | [swarm/tools/check_swarm.py](../swarm/tools/check_swarm.py) |
| 16 | Запуск сравнения без паттерна и с паттерном | [swarm/tools/run_baseline.sh](../swarm/tools/run_baseline.sh) |
| 17 | Проверка результатов сравнения | [swarm/tools/compare_baseline.py](../swarm/tools/compare_baseline.py) |
| 18 | Запуск сценария с одновременными заявками | [swarm/tools/run_count_scenario.sh](../swarm/tools/run_count_scenario.sh) |
| 19 | Проверка квоты количества объектов | [swarm/tools/compare_count_scenario.py](../swarm/tools/compare_count_scenario.py) |
| 20 | Сохранение показателей Prometheus | [swarm/tools/export_baseline_metrics.py](../swarm/tools/export_baseline_metrics.py) |
| 21 | Сохранение состояния кластера | [swarm/tools/collect_cluster.sh](../swarm/tools/collect_cluster.sh) |
| 22 | Вспомогательные обращения к сервисам | [swarm/tools/local_lab.py](../swarm/tools/local_lab.py) |
| 23 | Вспомогательный клиент HTTP-запросов | [swarm/tools/load_swarm.py](../swarm/tools/load_swarm.py) |
| 24 | Запуск проверки VS Code | [vscode/Start-Baseline.cmd](../vscode/Start-Baseline.cmd) |
| 25 | Измерение времени операций VS Code | [vscode/Measure-VSCode.ps1](../vscode/Measure-VSCode.ps1) |
| 26 | Расширение с проверочной операцией | [vscode/extension/extension.js](../vscode/extension/extension.js) |
| 27 | Планирование операций и запись результатов | [vscode/extension/runner.js](../vscode/extension/runner.js) |
| 28 | Обработка результатов VS Code | [vscode/analyze_results.py](../vscode/analyze_results.py) |
| 29 | Сверка записей сценария С2 | [analysis/audit_count.py](../analysis/audit_count.py) |
| 30 | Построение графика сравнения сценариев | [analysis/make_figures.py](../analysis/make_figures.py) |
| 31 | Запросы и экспорт показателей Prometheus | [swarm/tools/export_swarm_metrics.py](../swarm/tools/export_swarm_metrics.py) |
| 32 | Адаптер создания и сверки реальной ВМ | [utm/bridge.py](../utm/bridge.py) |
| 33 | Команды управления UTM | [utm/utm.applescript](../utm/utm.applescript) |
| 34 | Сервис выполнения с подключением UTM | [utm/sv_utm.py](../utm/sv_utm.py) |
| 35 | Проверка допуска и создания ВМ | [utm/driver.py](../utm/driver.py) |
| 36 | Подключение адаптера к сервису СВ | [utm/manager.py](../utm/manager.py) |
| 37 | Запуск управляющего скрипта на менеджере | [utm/manager.sh](../utm/manager.sh) |
| 38 | Управление опытом с Mac | [utm/control.py](../utm/control.py) |
| 39 | Запуск адаптера UTM | [utm/Start-Bridge.command](../utm/Start-Bridge.command) |
| 40 | Запуск демонстрационного опыта | [utm/Run-Demo.command](../utm/Run-Demo.command) |
| 41 | Удаление копии и восстановление стенда | [utm/Cleanup-Demo.command](../utm/Cleanup-Demo.command) |
| 42 | Подготовка ВМ и запуск измерений (фрагмент) | [experiments/availability/run_pair.py](../experiments/availability/run_pair.py) |
| 43 | Допуск пяти заявок и проверка резерва (фрагмент) | [experiments/availability/remote_driver.py](../experiments/availability/remote_driver.py) |
| 44 | Контрольная операция с файлом в VS Code (фрагмент) | [experiments/availability/windows/extension/extension.js](../experiments/availability/windows/extension/extension.js) |
| 45 | Планирование операций и проверка срока | [experiments/availability/windows/extension/runner.js](../experiments/availability/windows/extension/runner.js) |
| 46 | Проверка протокола и расчёт показателей (фрагмент) | [experiments/availability/analyze_pair.py](../experiments/availability/analyze_pair.py) |
| 47 | Пересчёт CPU за одинаковые 60 секунд | [analysis/analyze_availability_window.py](../analysis/analyze_availability_window.py) |

Для скриптов 42–44 и 46 в приложении приведены основные фрагменты. По ссылкам доступны полные рабочие файлы.

| 48 | План повторной серии измерений | [series_plan.py](../experiments/availability/series_plan.py) |
| 49 | Проверка восьми замеров и трёх повторных сравнений | [analyze_series.py](../experiments/availability/analyze_series.py) |

## Дисковый сценарий — приложение Г

| Скрипт | Название | Файл |
|---|---|---|
| 50 | План дискового опыта и проверка первичных данных | [protocol.py](../experiments/disk_capacity/protocol.py) |
| 51 | Управление дисковой серией с Mac | [run_disk.py](../experiments/disk_capacity/run_disk.py) |
| 52 | Подготовка и восстановление сервиса СР | [manager_disk.py](../experiments/disk_capacity/manager_disk.py) |
| 53 | Допуск заявок и сохранение состояния учёта | [remote_disk.py](../experiments/disk_capacity/remote_disk.py) |
| 54 | Создание тестового тома, нагрузка и очистка | [windows/Pool.ps1](../experiments/disk_capacity/windows/Pool.ps1) |
| 55 | Запуск измерений и сбор журналов Windows | [windows/Run-Disk.ps1](../experiments/disk_capacity/windows/Run-Disk.ps1) |
| 56 | Закрытие тестового профиля VS Code | [windows/Owned-Editor.ps1](../experiments/disk_capacity/windows/Owned-Editor.ps1) |
| 57 | Сохранение и проверка документа в VS Code | [windows/extension/extension.js](../experiments/disk_capacity/windows/extension/extension.js) |
| 58 | Планирование операций с ограничением времени | [windows/extension/runner.js](../experiments/disk_capacity/windows/extension/runner.js) |
| 59 | Независимая проверка итогов дисковой серии | [analyze_disk.py](../experiments/disk_capacity/analyze_disk.py) |
| 60 | Запуск дисковой серии на Mac | [Start-Disk.command](../experiments/disk_capacity/Start-Disk.command) |
| 61 | Восстановление стенда с Mac | [Cleanup-Disk.command](../experiments/disk_capacity/Cleanup-Disk.command) |
| 62 | Запуск клиента дискового опыта в Windows | [windows/Start-Disk.cmd](../experiments/disk_capacity/windows/Start-Disk.cmd) |
| 63 | Запуск очистки тестового тома в Windows | [windows/Cleanup-Disk.cmd](../experiments/disk_capacity/windows/Cleanup-Disk.cmd) |
| 64 | Описание проверочного расширения VS Code | [windows/extension/package.json](../experiments/disk_capacity/windows/extension/package.json) |
