# Служебные команды

`python scripts/langfuse.py init` генерирует локальные Docker credentials в
`infra/langfuse/.env`, не перезаписывая существующий файл. Команды `up`, `status`
и `down` управляют self-hosted стеком; `down` сохраняет volumes.
`python scripts/langfuse.py smoke` запускается в установленном окружении проекта
и проверяет синтетический trace через локальный Langfuse API. Пароль администратора
и API keys доступны в `.env`; скрипт не печатает их.

`python scripts/check.py` запускает Ruff lint, проверку форматирования и pytest
в текущем окружении. Команда используется локально, в Git-хуке и CI.

Подготовлен `smoke_windows.ps1`: установка из lockfile, проверки качества и
телеметрии M0. Профиль offline проверен на Windows. Проверки tray/chat, голоса,
отмены и перезапуска будут добавлены вместе с соответствующими компонентами.

`build_windows.ps1` для PyInstaller-сборки в формате onedir пока не реализован.

В сборку не должны попадать API keys, пользовательские базы, логи и веса STT по умолчанию.
