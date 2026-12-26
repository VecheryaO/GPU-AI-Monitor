# Компоненты дистрибутива

В комплекте для Windows x64 поставляются следующие компоненты. Условия каждого компонента сохраняются отдельно.

- Встраиваемый CPython 3.13 и его библиотеки — `runtime/LICENSE.txt`.
- Python-пакеты aiohttp, psutil, aiohappyeyeballs, aiosignal, attrs, frozenlist, idna, multidict, propcache и yarl. Точные версии перечислены в `manifest.json`, тексты лицензий находятся в соответствующих каталогах `runtime/Lib/site-packages/*.dist-info/`, включая подпапки licenses.
- Microsoft WebView2 SDK 1.0.4258.31, библиотеки .NET и загрузчик x64 — `desktop/WebView2-LICENSE.txt` и `desktop/WebView2-NOTICE.txt`.

Microsoft Edge WebView2 Runtime, .NET Framework, драйвер NVIDIA, ComfyUI и модели устанавливаются отдельно. Pillow и packaging используются для сборки.
