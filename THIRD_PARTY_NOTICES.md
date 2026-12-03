# Сторонние компоненты

Проект использует сторонние библиотеки и готовые модели. Их лицензии и права сохраняются за соответствующими авторами. Этот файл перечисляет источники; он не назначает лицензию исходному коду проекта или набору данных.

## Готовые модели

| Компонент | Источник и сведения |
|---|---|
| `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | [Репозиторий модели, закреплённая ревизия](https://huggingface.co/sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2/tree/e8f8c211226b894fcb81acc59f3b34ba3efd5f42). Лицензия модели — Apache-2.0. Используются готовые tokenizer и квантованный ONNX без дообучения. После установки источник, ревизия и контрольные суммы записаны в `artifacts/intent-router/manifest.json`; карточка автора сохраняется рядом как `README.md`. |
| `vosk-model-small-ru-0.22` | [Оригинальный архив модели Vosk](https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip). Лицензия модели — Apache-2.0. После установки сведения об источнике и контрольной сумме записаны в `artifacts/voice/vosk-model-small-ru-0.22/SOURCE.json`. Модель используется без дообучения. |
| GigaAM-v4 CTC INT8 | [Закреплённый ONNX-экспорт ai-babai](https://huggingface.co/ai-babai/gigaam-v4-onnx/tree/d39e2a200f596315acef7003d246b65a73e9a327), основанный на [GigaAM-v4](https://huggingface.co/ai-sage/GigaAM-v4). Лицензия — MIT. Установщик сохраняет только `ctc-e2e/model.int8.onnx`, `tokens.txt`, карточку модели и `LICENSE` в `artifacts/voice/gigaam-v4-ctc-int8/`. Это готовые квантованные веса; обучение и изменение весов в проекте не выполняются. |
| GigaAM-v3 RNN-T INT8 | [Закреплённый ONNX-экспорт istupakov](https://huggingface.co/istupakov/gigaam-v3-onnx/tree/322c3b29492673eb7d0b434bfa9dfb8653e34d02), основанный на [GigaAM-v3](https://huggingface.co/ai-sage/GigaAM-v3). Лицензия — MIT. Стандартный `setup_voice.py` сохраняет три ONNX-графа, словарь, конфигурацию, карточку и [лицензию исходного проекта](https://github.com/salute-developers/GigaAM/blob/e9bbf2e773eedd217c6f0d3b89b9728c41332b7d/LICENSE) в `artifacts/voice/gigaam-v3-rnnt-int8/`. В режиме `hybrid` модель распознаёт финальные смарт-ответы; обычные вопросы обслуживает v4. |
| Silero VAD | [Закреплённая ревизия Silero VAD](https://github.com/snakers4/silero-vad/tree/be95df9152c0d7618fa1edfeb296fc3dae32376f). Лицензия — MIT. Готовая модель выделения речевых участков `silero_vad.onnx` и `LICENSE` сохраняются в `artifacts/voice/silero-vad/`. VAD определяет наличие речи, а не личность говорящего. |

Модели скачиваются установочными скриптами из закреплённых источников с проверкой файлов. Условия модели не следует автоматически переносить на все библиотеки, архив заказов или исходники проекта.

Манифест голосовых моделей находится в `driver_demand/backend/voice_model_files.py`: SHA-256 закреплён для каждого скачиваемого файла, включая лицензии и карточки. Стандартная установка `scripts/setup_voice.py` подготавливает режим `hybrid` с Vosk, Silero и обеими GigaAM, записывает источники, ревизии и проверенные суммы в локальный `SOURCE.json` каждой модели. Сервер не скачивает веса во время обработки голосового запроса.

## Инструменты и библиотеки

- Python-зависимости перечислены в `pyproject.toml` и `requirements.lock`. Сведения о лицензиях входят в дистрибутивы соответствующих пакетов.
- Android SDK и инструменты сборки скачиваются с домена Google `dl.google.com`; JDK — [Microsoft Build of OpenJDK](https://aka.ms/download-jdk/microsoft-jdk-17.0.21.1-1-windows-x64.zip). Закреплённые адреса и контрольные суммы находятся в `android/setup_tools.py`. Инструменты устанавливаются локально, их условия распространения задаются поставщиками.
- Внешний доступ использует [cloudflared](https://github.com/cloudflare/cloudflared/releases/tag/2026.11.2). Установщик `scripts/setup_cloudflared.py` проверяет официальный исполняемый файл и сохраняет сведения о версии в `.tools/cloudflared/release.json`. Использование туннеля также зависит от условий сервиса Cloudflare.
- Озвучивание использует установленный в Windows голос через System.Speech/SAPI. Голосовые файлы Windows не входят в репозиторий.

## Набор данных

Пакет в `datasets/city-archive/` содержит исходные CSV, предоставленные для проекта. `manifest.json` фиксирует состав, размеры и SHA-256. Данные не являются генерацией проекта; лицензии библиотек и моделей не определяют права на их дальнейшее распространение.
