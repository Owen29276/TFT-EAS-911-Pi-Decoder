#!/usr/bin/env bash
# Create a self-signed HTTPS certificate for the dashboard.
#
# Browsers only allow the microphone (PTT, "Record via browser mic") on HTTPS
# pages, so the dashboard needs a certificate when you open it by IP/hostname.
#
#   bash tools/make_cert.sh          # writes certs/dashboard.crt + .key
#   sudo systemctl restart tft911-eas-web
#
# Then open https://<this machine>:5000 and accept the browser's warning once
# (it's your own certificate). Re-run if the machine's IP address changes.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p certs
chmod 700 certs

HOST=$(hostname)
SAN="DNS:${HOST},DNS:${HOST}.local,DNS:localhost,IP:127.0.0.1"
for ip in $(hostname -I 2>/dev/null || true); do
    case "$ip" in *:*) ;; *) SAN="${SAN},IP:${ip}" ;; esac   # IPv4 only
done

openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
    -keyout certs/dashboard.key -out certs/dashboard.crt \
    -subj "/CN=${HOST} TFT EAS 911 dashboard" \
    -addext "subjectAltName=${SAN}" 2>/dev/null
chmod 600 certs/dashboard.key
echo "Certificate written to certs/dashboard.crt (valid 10 years)"
echo "Covers: ${SAN}"
echo "Restart the dashboard:  sudo systemctl restart tft911-eas-web"
