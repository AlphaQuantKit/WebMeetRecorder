#!/bin/bash
set -e

mkdir -p /auth
chmod 700 /auth 2>/dev/null || true

auto_tls="${AUTO_GENERATE_TLS:-true}"
if [[ "$auto_tls" == "true" ]] && [[ -z "${WEB_TLS_CERT:-}" ]] && [[ -z "${WEB_TLS_KEY:-}" ]]; then
  mkdir -p /certs
  export WEB_TLS_CERT=/certs/fullchain.pem
  export WEB_TLS_KEY=/certs/privkey.pem

  if [[ ! -s "$WEB_TLS_CERT" ]] || [[ ! -s "$WEB_TLS_KEY" ]]; then
    if ! command -v openssl >/dev/null 2>&1; then
      echo "[webmeet] Existing image does not contain openssl; install it once or rebuild the image" >&2
      exit 1
    fi
    tls_host="${WEB_TLS_HOST:-webmeet.local}"
    if [[ ! "$tls_host" =~ ^[A-Za-z0-9.:-]+$ ]]; then
      echo "[webmeet] WEB_TLS_HOST contains invalid characters" >&2
      exit 1
    fi
    if [[ "$tls_host" == *:* ]] || [[ "$tls_host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
      tls_san="IP:${tls_host}"
    else
      tls_san="DNS:${tls_host}"
    fi

    echo "[webmeet] Generating a persistent self-signed TLS certificate for ${tls_host}"
    openssl req \
      -x509 \
      -nodes \
      -newkey rsa:3072 \
      -sha256 \
      -days 825 \
      -keyout "$WEB_TLS_KEY" \
      -out "$WEB_TLS_CERT" \
      -subj "/CN=${tls_host}" \
      -addext "subjectAltName=${tls_san}" \
      -addext "basicConstraints=critical,CA:FALSE" \
      >/dev/null 2>&1
  fi

  chmod 600 "$WEB_TLS_KEY"
  chmod 644 "$WEB_TLS_CERT"
  echo -n "[webmeet] TLS certificate "
  openssl x509 \
    -in "$WEB_TLS_CERT" \
    -noout \
    -sha256 \
    -fingerprint
fi

rm -f /tmp/.X0-lock

Xvfb :0 \
  -screen 0 1x1x24 \
  -ac \
  -noreset &

export DISPLAY=:0

sleep 1

pulseaudio \
  --start \
  --exit-idle-time=-1 \
  --log-level=error

sleep 1

echo "[webmeet] PulseAudio ready. Starting Web/API..."

exec python3 /app/server.py
