# Эксперимент с наблюдениями одного водителя

В проекте сохранён отдельный исследовательский вариант прогноза по наблюдениям одного водителя. Его код находится в `driver_demand/model.py`, `training.py`, `predictor.py` и `observations.py`.

Он использует команды `demo-data`, `train`, `predict` и `serve`. Основной общий сервер использует другие команды: `import-city`, `train-city`, `serve-city`; Android-демонстрация запускается через `driver_demand.demo_server`.

Независимый пример эксперимента:

```powershell
.\.venv\Scripts\python.exe -m driver_demand demo-data --output data/legacy-synthetic --days 35 --zones 6
.\.venv\Scripts\python.exe -m driver_demand train --data data/legacy-synthetic --output artifacts/legacy-experiment --epochs 20
.\.venv\Scripts\python.exe -m driver_demand predict --model artifacts/legacy-experiment --text "Где ожидается спрос на ближайшие 30 минут?"
```

`demo-data` создаёт **синтетические данные** для проверки кода. Их результаты не оценивают качество на реальном городском архиве. Используйте отдельные каталоги для экспериментов; полученные `model.pt` несовместимы с основными `city.pt` и `pricing.pt`.

Этот режим не требуется для подготовки данных, запуска панели, подключения Android или показа городской симуляции.
