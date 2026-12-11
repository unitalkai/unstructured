#!/bin/sh
set -eu

certbot certonly --non-interactive --agree-tos --email atouch@unitalk.ai \
  --webroot --webroot-path /var/www/files-parser \
  --cert-name files-parser.unitalk.ai --domain files-parser.unitalk.ai \
  --keep-until-expiring

install -d -m 0755 /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/files-parser-nginx <<'HOOK'
#!/bin/sh
set -eu
systemctl reload nginx
HOOK
chmod 0755 /etc/letsencrypt/renewal-hooks/deploy/files-parser-nginx

cat > /etc/nginx/conf.d/files-parser-tls.conf <<'NGINX'
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name files-parser.unitalk.ai;

    ssl_certificate /etc/letsencrypt/live/files-parser.unitalk.ai/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/files-parser.unitalk.ai/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    client_max_body_size 201m;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_request_buffering off;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
    }
}
NGINX
nginx -t
systemctl reload nginx
systemctl enable --now certbot.timer
