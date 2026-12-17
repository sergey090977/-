#!/usr/bin/env bash
# Встановлення HedgeBot на Ubuntu 22.04+. Запускати з папки репозиторію:  bash deploy/install.sh
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"

echo "==> Системні пакети (python3-venv)"
if ! python3 -m venv --help >/dev/null 2>&1 || ! dpkg -s python3-venv >/dev/null 2>&1; then
  apt-get update -y && apt-get install -y python3-venv
fi

echo "==> Віртуальне середовище і бібліотеки"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

[ -f config.yaml ] || cp config.example.yaml config.yaml
[ -f .env ] || { cp .env.example .env; chmod 600 .env; }

echo "==> Служба systemd (hedgebot)"
cat > /etc/systemd/system/hedgebot.service <<UNIT
[Unit]
Description=HedgeBot (Kraken manual -> Lighter hedge)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python -m hedgebot run
Restart=always
RestartSec=10
# ресурси: щоб бот ніколи не заважав нодам
MemoryMax=400M
CPUQuota=25%

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload

echo
echo "Готово. Далі:"
echo "  1) nano $DIR/.env          — впиши ключі"
echo "  2) nano $DIR/config.yaml   — перевір налаштування (mode: paper для тесту)"
echo "  3) $DIR/.venv/bin/python -m hedgebot check"
echo "  4) systemctl enable --now hedgebot   — запуск у фоні + автозапуск"
echo "  5) journalctl -u hedgebot -f         — дивитись лог"
