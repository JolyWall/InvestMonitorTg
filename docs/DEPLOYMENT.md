# Развёртывание

Этап установки требует отдельного подтверждения владельца VPS. Подготовьте Python 3.12 и uv, отдельного системного пользователя `invest-monitor` и собственную копию проекта в `/opt/invest-monitor`. Установите зависимости в этом каталоге командой `uv sync --locked --no-dev --python 3.12`. Пользователь службы должен читать проект и исполнять Python из его виртуального окружения. Если интерпретатор установлен через uv в домашний каталог установщика, подготовьте доступный системный интерпретатор для виртуального окружения.

Создайте `/etc/invest-monitor/invest-monitor.env` из шаблона и установите владельца root и режим 0600. Создайте `/var/lib/invest-monitor` с владельцем `invest-monitor` и режимом 0700. Из каталога проекта запустите миграцию от имени этого пользователя с `DATABASE_PATH=/var/lib/invest-monitor/invest_monitor.db`.

Установите три файла из `deploy/systemd` в `/etc/systemd/system`. Проверьте конфигурацию командой `systemd-analyze verify`, затем выполните `systemctl daemon-reload` и включите только службы проекта:

```bash
systemctl enable --now invest-monitor.service invest-monitor-backup.timer
systemctl start invest-monitor-backup.service
systemctl status invest-monitor.service invest-monitor-backup.timer
```

В личном Telegram-чате проверьте `/start`, `/status`, выбранные счета и получение пробного отчёта. Проверьте копию восстановлением в отдельный файл. Приложение использует исходящие соединения, входящий порт ему не нужен.

## Дополнительный сертификат для Т-Инвестиций

Если запрос с VPS к REST API Т-Инвестиций требует дополнительного доверенного CA, скачайте официальный сертификат с [Госуслуг](https://www.gosuslugi.ru/crt). Сохраните его в PEM-формате, например в `/etc/invest-monitor/tinvest-ca.pem`. Файл должен быть доступен службе на чтение и защищён от изменения пользователем службы. Каталог `/etc/invest-monitor` подходит для конфигурации с `ProtectHome=true`.

В `/etc/invest-monitor/invest-monitor.env` задайте:

```dotenv
TINVEST_CA_FILE=/etc/invest-monitor/tinvest-ca.pem
```

Перезапустите `invest-monitor.service`. Приложение добавит CA к стандартным доверенным корням в отдельной HTTPS-сессии брокера. В этой сессии проверяются сертификат и имя сервера, а запросы идут напрямую к API без прокси из окружения и без перенаправлений. Telegram использует свою HTTPS-сессию. Задавать `SSL_CERT_FILE` для этой цели не требуется. Пустое значение `TINVEST_CA_FILE` возвращает стандартное TLS-доверие и использование прокси из окружения для брокера.
