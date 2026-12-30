# Сборка в Windows x64

Используйте чистый клон, CPython 3.13 x64, PowerShell, Node.js для проверки JavaScript и компилятор .NET Framework 4.x в Windows. Скрипт подготовки загружает встраиваемый Python и WebView2 SDK. Установленные GPU и ComfyUI для модульных тестов не требуются.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt packaging Pillow
.\tools\prepare.ps1
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe test_energy.py
node --check assets/app.js
.\.venv\Scripts\python.exe build.py --python-root runtime
.\.venv\Scripts\python.exe tools/check_package.py
```

Проверьте код возврата каждого шага. Версия задаётся в `version.py`. В dist появятся EXE, ZIP и SHA256SUMS.txt. Проверка сравнивает встроенный архив с отдельным ZIP, проверяет содержимое, хэши и лицензии. Рабочий процесс GitHub создаёт артефакты без автоматической публикации релиза.

Для проверки интерфейса используйте свободный тестовый порт и отдельный каталог данных. Режим `--smoke` сохраняет снимки страниц и завершает окно. После проверки завершите только выделенный тестовый сборщик. Снимки могут содержать информацию о компьютере и приложениях.

```powershell
.\dist\GPU-Monitor-AI-1.3.0-rc.8.exe --smoke --port 8794 --data-dir "$PWD\qa-test\data" --snapshot-dir "$PWD\qa-test\screens"
```

Для длительной проверки уже работающего сборщика используйте `soak.py --help`. Наблюдатель только читает его данные. Проверку после перезагрузки или пропусков измерений начинайте заново.
