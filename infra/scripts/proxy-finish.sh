#!/bin/sh
set -eu

# The direct HTTPS endpoint replaces the previously configured tunnel.
if systemctl cat files-parser-cloudflared.service >/dev/null 2>&1; then
  systemctl disable --now files-parser-cloudflared.service
fi
