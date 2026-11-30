# Разработка и проверки

Основная работа ведётся в рабочей папке проекта. Папка публикации — отдельная чистая копия для GitHub; изменения переносятся в неё проверяемым экспортом. Активные базы, локальные ключи и окружения между этими папками не копируются.

Все команды выполняются из корня рабочей папки после подготовки окружения по [README](../README.md).

## Автоматические проверки

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Для выбранного набора передайте путь к файлу, например:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_server_panel.py -q
```

Тесты проверяют программное поведение. Они не заменяют нагрузочную оценку сервера, измерение точности на новом периоде или проверку телефона в автомобиле.

## Данные и модели

Проверка целостности включённого пакета без распаковки:

```powershell
.\.venv\Scripts\python.exe scripts/data_bundle.py verify --bundle datasets/city-archive
```

Подготовка архива и базы:

```powershell
.\.venv\Scripts\python.exe scripts/prepare_demo.py
```

Если изменились исходные CSV, сначала обновите компактный пакет для публикации:

```powershell
.\.venv\Scripts\python.exe scripts/data_bundle.py pack --source data/raw/drivee_case_data/data --output datasets/city-archive
```

В новый пакет включаются все записи пяти основных таблиц. Для отдельного полного пакета используйте `--full` и другой каталог `--output`. После изменения архива импортируйте его в новую базу и заново оцените модели; сохранённый прогон другого архива повторно использовать нельзя.

Для новой модели выбирайте новую папку, затем сравнивайте метрики с базовым прогнозом:

```powershell
.\.venv\Scripts\python.exe -m driver_demand train-city --db data/server/city-v1.sqlite3 --output artifacts/city-experiment --epochs 20 --pricing-epochs 15
```

Обучение требует импортированного полного городского архива. Речевые модели и MiniLM устанавливаются отдельными скриптами и не дообучаются.

## Проверка голосового пути

Установите Vosk и MiniLM, а также русский голос SAPI в Windows. Создайте воспроизводимые тестовые записи:

```powershell
.\.venv\Scripts\python.exe scripts/make_voice_fixtures.py
```

Генератор подготавливает `runs/voice-check/no_wake.wav`, `wake_command.wav` и `wake_break.wav`. Это синтезированные записи для проверки обработки аудио; они не измеряют распознавание живой речи или работу микрофона Android.

Проверить один WAV можно без запуска HTTP-сервера:

```powershell
.\.venv\Scripts\python.exe scripts/check_voice.py runs/voice-check/wake_command.wav --expect-command
```

`check_voice.py` требует путь к WAV. Допускается собственная запись PCM16 WAV; скрипт приводит частоту и число каналов к формату распознавателя.

Интеграционная проверка архивной симуляции, API и голоса использует те же три WAV и отдельную временную копию базы:

```powershell
.\.venv\Scripts\python.exe -m examples.check_city_replay_api
```

Для проверки реального HTTP-обмена сначала запустите отдельный демонстрационный сервер, например в другом терминале:

```powershell
.\.venv\Scripts\python.exe -m driver_demand.demo_server --host 127.0.0.1 --port 8001 --db data/voice-test/city-demo.sqlite3
```

Затем используйте код, показанный именно этим сервером:

```powershell
$voicePairingCode = Read-Host 'Код отдельного тестового сервера'
.\.venv\Scripts\python.exe -m examples.smoke_voice --server http://127.0.0.1:8001 --pairing-code $voicePairingCode
```

Проверка создаёт демонстрационного клиента и выполняет запросы. Используйте отдельную базу, чтобы не влиять на показываемую экспертам симуляцию. Отчёты формируются локально в `runs/` и не включаются в публикацию.

## Android

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-Android.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\android\build.ps1
```

После изменений интерфейса соберите и проверьте приложение на устройстве. Экспорт автоматически берёт свежий APK из `android/app/build/outputs/apk/debug/` и помещает его в `downloads/driver-ai-demo.apk` публикационной копии; если локальной сборки нет, используется уже подготовленный файл из `downloads/`. Компиляция и проверка подписи сами по себе не проверяют расположение элементов или реальный микрофон. Инструментальный тест описан в `android/ui-test/README.txt`.

## Перенос обновлений в папку публикации

Запускайте экспорт **из основной рабочей папки**, а не из публикационной копии. Сначала просмотрите изменения:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Export-GitHub.ps1 -DryRun
```

Затем выполните перенос:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Export-GitHub.ps1
```

По умолчанию назначение — соседняя папка `Hackathon Drivee Navier-Stokes`. Для другого расположения добавьте `-Destination "путь к папке публикации"` к обеим командам.

Экспорт выбирает исходники, документацию, тесты, компактный пакет данных, публикационный APK и согласованные файлы моделей. `.git`, локальные окружения, активные базы, ключи, настройки Android SDK и журналы целевой папки сохраняются.

Файл `.publication-manifest.json` хранит контрольные суммы ранее перенесённых файлов. Если управляемый файл независимо изменён в целевой папке, экспорт сообщает конфликт и отказывается от переноса. Сначала сравните изменения, перенесите нужные правки в основную рабочую папку и согласуйте конфликт; не удаляйте манифест для обхода проверки.

Экспорт не выполняет `git commit` или `git push`. После переноса проверьте diff и тесты в публикационной копии, затем отправьте выбранные изменения обычным процессом Git.
