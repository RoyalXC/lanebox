#!/usr/bin/env bash
set -euo pipefail

# Generate a local development Root CA and wildcard certificate for *.<base_domain>.

BASE_DOMAIN="${LANEBOX_BASE_DOMAIN:-lane.example.test}"
OUT_DIR="${LANEBOX_TLS_DIR:-/etc/lanebox/tls}"
DAYS="${LANEBOX_TLS_DAYS:-825}"

usage() {
  echo "Usage: $0 [--domain <base_domain>] [--out-dir <dir>] [--days <days>]" >&2
  exit 2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --domain)
      BASE_DOMAIN="${2:-}"
      shift 2
      ;;
    --out-dir)
      OUT_DIR="${2:-}"
      shift 2
      ;;
    --days)
      DAYS="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      ;;
  esac
done

if [[ ! "$BASE_DOMAIN" =~ ^[a-zA-Z0-9.-]+$ ]]; then
  echo "Invalid domain: $BASE_DOMAIN" >&2
  exit 2
fi

command -v openssl >/dev/null 2>&1 || { echo "openssl is required" >&2; exit 1; }
mkdir -p "$OUT_DIR"

CA_KEY="$OUT_DIR/ca.key"
CA_CRT="$OUT_DIR/ca.crt"
SRV_KEY="$OUT_DIR/wildcard.key"
SRV_CSR="$OUT_DIR/wildcard.csr"
SRV_CRT="$OUT_DIR/wildcard.crt"
EXT_CFG="$OUT_DIR/wildcard.ext"

if [ ! -f "$CA_KEY" ] || [ ! -f "$CA_CRT" ]; then
  openssl req -x509 -new -nodes -newkey rsa:2048 -sha256 -days 3650 \
    -subj "/CN=LaneBox Local Dev Root CA" \
    -keyout "$CA_KEY" -out "$CA_CRT"
  chmod 600 "$CA_KEY"
fi

cat > "$EXT_CFG" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage=digitalSignature,nonRepudiation,keyEncipherment,dataEncipherment
subjectAltName=DNS:*.${BASE_DOMAIN},DNS:${BASE_DOMAIN},DNS:deploy.${BASE_DOMAIN}
EOF

openssl req -new -nodes -newkey rsa:2048 \
  -subj "/CN=*.${BASE_DOMAIN}" \
  -keyout "$SRV_KEY" -out "$SRV_CSR"
chmod 600 "$SRV_KEY"

openssl x509 -req -in "$SRV_CSR" -CA "$CA_CRT" -CAkey "$CA_KEY" -CAcreateserial \
  -out "$SRV_CRT" -days "$DAYS" -sha256 -extfile "$EXT_CFG"

rm -f "$SRV_CSR" "$EXT_CFG"
echo "Generated LaneBox wildcard certificate:"
echo "  CA : $CA_CRT"
echo "  CRT: $SRV_CRT"
echo "  KEY: $SRV_KEY"
