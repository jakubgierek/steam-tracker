#!/usr/bin/env bash
# Instalacja i aktualizacja Steam Trackera na Ubuntu (usługi systemd).
# Uruchom z folderu projektu jako zwykły użytkownik (np. ubuntu):
#     bash deploy/install.sh
# Po `git pull` uruchom ponownie — zaktualizuje biblioteki i zrestartuje usługi.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="$(id -un)"
UNITS="steam-tracker-worker.service steam-tracker-web.service steam-tracker-backup.service steam-tracker-backup.timer"

if [ "$APP_USER" = "root" ]; then
  echo "Uruchom jako zwykły użytkownik (np. ubuntu), nie jako root." >&2
  exit 1
fi

echo "==> Pakiety systemowe"
sudo apt-get update -qq
sudo apt-get install -y -qq python3 python3-venv sqlite3 > /dev/null

echo "==> Środowisko Pythona w $APP_DIR/.venv"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
mkdir -p "$APP_DIR/data"

echo "==> Ustawienia /etc/steam-tracker.env"
if [ ! -f /etc/steam-tracker.env ]; then
  sudo install -m 644 "$APP_DIR/deploy/steam-tracker.env.example" /etc/steam-tracker.env
  echo "    utworzono z deploy/steam-tracker.env.example"
else
  echo "    już istnieje — bez zmian"
fi

echo "==> Usługi systemd"
for unit in $UNITS; do
  sed -e "s|@USER@|$APP_USER|g" -e "s|@DIR@|$APP_DIR|g" "$APP_DIR/deploy/$unit" \
    | sudo tee "/etc/systemd/system/$unit" > /dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable -q steam-tracker-worker.service steam-tracker-web.service steam-tracker-backup.timer
sudo systemctl restart steam-tracker-worker.service steam-tracker-web.service
sudo systemctl start steam-tracker-backup.timer

PORT="$(sed -n 's/^STEAM_TRACKER_PORT=//p' /etc/steam-tracker.env | tail -n 1)"
PORT="${PORT:-8080}"
echo
echo "==> Czekam na panel (port $PORT)"
ok=0
for _ in $(seq 1 20); do
  if python3 -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:$PORT/healthz', timeout=2)" 2>/dev/null; then
    ok=1
    break
  fi
  sleep 1
done
systemctl --no-pager --lines=0 status steam-tracker-worker.service steam-tracker-web.service || true
echo
if [ "$ok" = 1 ]; then
  echo "Gotowe. Panel działa na http://127.0.0.1:$PORT (tylko na serwerze)."
else
  echo "Panel nie odpowiada — sprawdź: journalctl -u steam-tracker-web -n 50"
fi
echo "Logi workera na żywo: journalctl -u steam-tracker-worker -f"
