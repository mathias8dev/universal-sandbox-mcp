#!/usr/bin/env bash
# Operator-side dependency installation. No Cloudflare credentials or account token are installed by this script.
set -euo pipefail
if command -v cloudflared >/dev/null; then exit 0; fi
choice=${SETUP_INSTALL_CLOUDFLARED:-}
if [[ -z $choice && -t 0 ]]; then read -r -p 'cloudflared missing. Install from the official Cloudflare APT repository? [Y/n]: ' choice; choice=${choice:-y}; fi
case "${choice,,}" in 1|y|yes) ;; *) echo 'Install cloudflared on the host first, or set SETUP_INSTALL_CLOUDFLARED=1 on Debian/Ubuntu. See README.' >&2; exit 1;; esac
command -v apt-get >/dev/null || { echo 'Automatic installation requires Debian/Ubuntu APT; install cloudflared manually.' >&2; exit 1; }
if [[ $EUID -eq 0 ]]; then PRIV=(); else PRIV=(sudo); fi
# Use an existing configured APT repository when possible.
"${PRIV[@]}" apt-get update
if apt-cache show cloudflared >/dev/null 2>&1 && apt-cache show cloudflared 2>/dev/null | grep -q '^Package: cloudflared$'; then
  "${PRIV[@]}" apt-get install -y cloudflared
else
  "${PRIV[@]}" apt-get install -y curl ca-certificates
  tmp=$(mktemp -d); trap 'rm -rf -- "$tmp"' EXIT
  curl --proto '=https' --tlsv1.2 -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o "$tmp/cloudflare.gpg"
  printf '%s\n' 'deb [signed-by=/usr/share/keyrings/universal-sandbox-cloudflare.gpg] https://pkg.cloudflare.com/cloudflared any main' > "$tmp/cloudflared.list"
  if [[ -e /etc/apt/sources.list.d/universal-sandbox-cloudflared.list ]]; then
    cmp -s "$tmp/cloudflared.list" /etc/apt/sources.list.d/universal-sandbox-cloudflared.list || { echo 'Existing Cloudflare APT source differs; inspect it first.' >&2; exit 1; }
  else
    "${PRIV[@]}" install -d -m 0755 /usr/share/keyrings
    "${PRIV[@]}" install -m 0644 "$tmp/cloudflare.gpg" /usr/share/keyrings/universal-sandbox-cloudflare.gpg
    "${PRIV[@]}" install -m 0644 "$tmp/cloudflared.list" /etc/apt/sources.list.d/universal-sandbox-cloudflared.list
  fi
  "${PRIV[@]}" apt-get update
  "${PRIV[@]}" apt-get install -y cloudflared
fi
command -v cloudflared >/dev/null || { echo 'cloudflared installation did not make the executable available.' >&2; exit 1; }
