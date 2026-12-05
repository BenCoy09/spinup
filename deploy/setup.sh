#!/usr/bin/env bash
# Run once on a fresh Ubuntu 24.04 server, from inside the spinup folder: bash deploy/setup.sh
set -euo pipefail
cd "$(dirname "$0")/.."
APP_DIR="$(pwd)"
sudo apt-get update -y
sudo apt-get install -y docker.io git nginx python3-venv unzip
sudo usermod -aG docker "$USER"
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

if [ ! -f /etc/spinup.env ]; then
sudo tee /etc/spinup.env >/dev/null <<ENV
GEMINI_API_KEY=paste-key-here
GEMINI_MODEL=gemini-3.5-flash-lite
GROQ_API_KEY=
STATS_SALT=$(head -c 12 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')
ENV
sudo chmod 600 /etc/spinup.env
fi

sudo tee /etc/systemd/system/spinup.service >/dev/null <<UNIT
[Unit]
Description=Spinup
After=network.target docker.service
[Service]
User=$USER
WorkingDirectory=$APP_DIR
EnvironmentFile=/etc/spinup.env
ExecStart=$APP_DIR/.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/nginx/sites-available/spinup >/dev/null <<'NGX'
server {
  listen 80 default_server;
  server_name _;
  client_max_body_size 1m;
  location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_buffering off;
    proxy_read_timeout 3600s;
  }
}
NGX
sudo ln -sf /etc/nginx/sites-available/spinup /etc/nginx/sites-enabled/spinup
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

echo '0 4 * * * root docker system prune -af --filter until=24h >/dev/null 2>&1' | sudo tee /etc/cron.d/spinup-prune >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable spinup
echo
echo "Next: sudo nano /etc/spinup.env   (paste your keys, Ctrl+O, Enter, Ctrl+X)"
echo "Then: sudo systemctl restart spinup"
