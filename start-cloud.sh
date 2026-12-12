#!/usr/bin/env bash
set +x
set -eu
umask 077
cd "$(dirname "$0")"

missing=()
for name in TELEGRAM_BOT_TOKEN TINVEST_TOKEN ALLOWED_TELEGRAM_USER_IDS; do
    if [[ -z "${!name:-}" ]]; then
        missing+=("$name")
    fi
done
if (( ${#missing[@]} )); then
    echo "Добавьте в параметры среды Codex: ${missing[*]}" >&2
    exit 1
fi

uv sync --locked --no-dev --inexact
.venv/bin/alembic upgrade head
exec .venv/bin/python -m invest_monitor.main
