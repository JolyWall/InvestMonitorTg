# Invest Monitor Bot

Персональный Telegram-бот для чтения портфеля Т‑Инвестиций. Интерфейс на русском. По команде и по расписанию создаёт локальные снимки, обновляет позиции и операции, показывает карточки акций и облигаций, историю, графики и объявленные выплаты. Поддерживает выбор счетов, CSV/XLSX и одноразовые ценовые пороги.

## Локальная настройка

Установите Python 3.12 и uv. Выполните в каталоге проекта:

```bash
uv sync --locked --python 3.12
umask 077
cp -n .env.example .env
chmod 600 .env
uv run --locked alembic upgrade head
```

Для запуска заполните `.env` непосредственно в защищённом окружении. `TINVEST_TOKEN` должен иметь права только на чтение, `TELEGRAM_BOT_TOKEN` выдаёт BotFather, `ALLOWED_TELEGRAM_USER_IDS` принимает JSON-массив числовых ID. Затем выполните `uv run --locked python -m invest_monitor.main`. Когда появится первый снимок, откройте `/start` в личном чате бота. Синтетические проверки работают без токенов.

Для автоматических отчётов укажите `REPORT_EXCHANGE` по ответу `TradingSchedules` и установите `REPORT_MODE` в `main`, `evening`, `both` или `fixed`. Для режима `fixed` задайте время `REPORT_LOCAL_TIME`. При `HIDE_REPORT_AMOUNTS=true` автоматические отчёты скрывают абсолютные суммы.

## Проверки

```bash
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked mypy src
uv run --locked pytest
```

Ограничения и оставшиеся работы перечислены в [ROADMAP.md](ROADMAP.md). Запуск на VPS описан в [инструкции развёртывания](docs/DEPLOYMENT.md).

- [Контракт брокера](docs/API_CAPABILITIES.md)
- [Финансовая методология](docs/FINANCIAL_METHODOLOGY.md)
- [Архитектура](docs/ARCHITECTURE.md)
- [Схема базы](docs/DATABASE.md)
- [Безопасность](docs/SECURITY.md)
- [Резервное копирование](docs/BACKUP_AND_RESTORE.md)
- [Диагностика](docs/TROUBLESHOOTING.md)

## Запуск в Codex Cloud

В настройках текущей среды задайте переменные времени выполнения. Привяжите TELEGRAM_BOT_TOKEN и TINVEST_TOKEN к секретам Vault. Для брокера используйте доступ только на чтение. В ALLOWED_TELEGRAM_USER_IDS укажите JSON-массив, например `[123456789]`. После применения параметров запустите `bash start-cloud.sh` из каталога проекта. Скрипт проверяет наличие переменных, устанавливает зависимости и применяет миграции. Срок работы процесса ограничен временем жизни запущенной среды.
