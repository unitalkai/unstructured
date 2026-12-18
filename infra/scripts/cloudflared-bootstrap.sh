#!/bin/sh
set -eu
export DEBIAN_FRONTEND=noninteractive

install -m 0755 -d /usr/share/keyrings
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg \
  -o /usr/share/keyrings/cloudflare-main.gpg
printf '%s\n' \
  'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' \
  > /etc/apt/sources.list.d/cloudflared.list
apt-get update -qq
apt-get install -y -qq cloudflared

cat > /usr/local/sbin/files-parser-fetch-tunnel-token <<'SCRIPT'
#!/bin/sh
set -eu
umask 077
az login --identity --output none
az keyvault secret show --vault-name kv-filesparse-prod-b31a \
  --name cloudflare-tunnel-token --query value -o tsv \
  > /run/files-parser-cloudflared/token
test -s /run/files-parser-cloudflared/token
SCRIPT
chmod 0700 /usr/local/sbin/files-parser-fetch-tunnel-token

cat > /etc/systemd/system/files-parser-cloudflared.service <<'UNIT'
[Unit]
Description=Cloudflare Tunnel for files-parser
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=notify
RuntimeDirectory=files-parser-cloudflared
RuntimeDirectoryMode=0700
Environment=AZURE_CORE_ONLY_SHOW_ERRORS=true
ExecStartPre=/usr/local/sbin/files-parser-fetch-tunnel-token
ExecStart=/usr/bin/cloudflared --no-autoupdate --metrics 127.0.0.1:20241 tunnel run --token-file /run/files-parser-cloudflared/token
Restart=always
RestartSec=10s
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable files-parser-cloudflared.service
systemctl start --no-block files-parser-cloudflared.service
