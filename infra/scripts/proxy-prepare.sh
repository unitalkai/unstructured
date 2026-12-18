#!/bin/sh
set -eu
export DEBIAN_FRONTEND=noninteractive

if command -v nginx >/dev/null 2>&1 \
  && [ ! -f /etc/nginx/conf.d/files-parser.conf ] \
  && [ ! -f /var/lib/files-parser/nginx-managed ]; then
  echo "Existing nginx installation is not managed by this deployment; refusing to change it." >&2
  exit 1
fi
install -d -m 0755 /var/lib/files-parser
touch /var/lib/files-parser/nginx-managed
apt-get update -qq
apt-get install -y -qq nginx certbot

# Disable only the stock site installed by the nginx package on this VM.
default_target=$(readlink /etc/nginx/sites-enabled/default 2>/dev/null || true)
if [ "$default_target" = '/etc/nginx/sites-available/default' ] \
  || [ "$default_target" = '../sites-available/default' ]; then
  if [ -e /etc/nginx/sites-available/default.files-parser-disabled ]; then
    echo "Default-site backup already exists; refusing to replace it." >&2
    exit 1
  fi
  mv /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default.files-parser-disabled
fi

install -d -m 0755 /var/www/files-parser/.well-known/acme-challenge
printf '%s\n' 'files-parser-acme-ready' \
  > /var/www/files-parser/.well-known/acme-challenge/files-parser-preflight-b31a
cat > /etc/nginx/conf.d/files-parser.conf <<'NGINX'
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    return 444;
}

server {
    listen 80;
    listen [::]:80;
    server_name files-parser.unitalk.ai;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/files-parser;
        default_type text/plain;
        try_files $uri =404;
    }

    location / {
        return 301 https://files-parser.unitalk.ai$request_uri;
    }
}
NGINX
nginx -t
systemctl enable nginx
systemctl reload nginx
