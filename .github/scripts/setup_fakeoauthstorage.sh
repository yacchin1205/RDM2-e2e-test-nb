#!/bin/bash
set -xeuo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
FIXTURE_DIR=$(cd "${SCRIPT_DIR}/../../docker/fakeoauthstorage" && pwd)
USAGE='Usage: setup_fakeoauthstorage.sh <prepare|install> <googledrive|dropbox|onedrive> <RDM directory> | down'
COMMAND=${1:?${USAGE}}
FAKEOAUTHSTORAGE_HOST=192.168.168.167:19443
FAKEOAUTHSTORAGE_URL=https://${FAKEOAUTHSTORAGE_HOST}

case "$COMMAND" in
  prepare)
    PROVIDER=${2:?${USAGE}}
    RDM_DIR=${3:?${USAGE}}
    mkdir -p "${FIXTURE_DIR}/.state"
    openssl req -x509 -newkey rsa:2048 -nodes -days 3 \
      -keyout "${FIXTURE_DIR}/.state/server.key" \
      -out "${FIXTURE_DIR}/.state/server.crt" \
      -subj '/CN=192.168.168.167' \
      -addext 'subjectAltName=IP:192.168.168.167' \
      -addext 'basicConstraints=critical,CA:TRUE'
    chmod 644 "${FIXTURE_DIR}/.state/server.key"
    set +x
    client_secret=$(openssl rand -hex 16)
    cat > "${FIXTURE_DIR}/.state/fakeoauthstorage.env" <<ENV
FAKEOAUTHSTORAGE_PROVIDER=${PROVIDER}
FAKEOAUTHSTORAGE_CLIENT_ID=rdm-e2e
FAKEOAUTHSTORAGE_CLIENT_SECRET=${client_secret}
FAKEOAUTHSTORAGE_REDIRECT_URI=http://192.168.168.167:5000/oauth/callback/${PROVIDER}/
ENV
    case "$PROVIDER" in
      googledrive)
        cat > "${RDM_DIR}/addons/googledrive/settings/local.py" <<SETTINGS
CLIENT_ID = 'rdm-e2e'
CLIENT_SECRET = '${client_secret}'
OAUTH_BASE_URL = '${FAKEOAUTHSTORAGE_URL}/o/oauth2/'
API_BASE_URL = '${FAKEOAUTHSTORAGE_URL}/'
SETTINGS
        set -x
        cat >> "${RDM_DIR}/.docker-compose.wb.env" <<ENV

GOOGLEDRIVE_PROVIDER_CONFIG_BASE_URL=${FAKEOAUTHSTORAGE_URL}/drive/v2
GOOGLEDRIVE_PROVIDER_CONFIG_BASE_UPLOAD_URL=${FAKEOAUTHSTORAGE_URL}/upload/drive/v2
ENV
        ;;
      dropbox)
        cat > "${RDM_DIR}/addons/dropbox/settings/local.py" <<SETTINGS
DROPBOX_KEY = 'rdm-e2e'
DROPBOX_SECRET = '${client_secret}'
DROPBOX_OAUTH_AUTH_ENDPOINT = '${FAKEOAUTHSTORAGE_URL}/oauth2/authorize'
DROPBOX_OAUTH_TOKEN_ENDPOINT = '${FAKEOAUTHSTORAGE_URL}/oauth2/token'
SETTINGS
        set -x
        # The Dropbox SDK used by RDM takes its API hosts from the environment.
        cat >> "${RDM_DIR}/.docker-compose.env" <<ENV

DROPBOX_API_HOST=${FAKEOAUTHSTORAGE_HOST}
DROPBOX_API_CONTENT_HOST=${FAKEOAUTHSTORAGE_HOST}
ENV
        cat >> "${RDM_DIR}/.docker-compose.wb.env" <<ENV

DROPBOX_PROVIDER_CONFIG_BASE_URL=${FAKEOAUTHSTORAGE_URL}/2
DROPBOX_PROVIDER_CONFIG_BASE_CONTENT_URL=${FAKEOAUTHSTORAGE_URL}/2/
ENV
        ;;
      onedrive)
        cat > "${RDM_DIR}/addons/onedrive/settings/local.py" <<SETTINGS
ONEDRIVE_KEY = 'rdm-e2e'
ONEDRIVE_SECRET = '${client_secret}'
ONEDRIVE_OAUTH_AUTH_ENDPOINT = '${FAKEOAUTHSTORAGE_URL}/common/oauth2/v2.0/authorize'
ONEDRIVE_OAUTH_TOKEN_ENDPOINT = '${FAKEOAUTHSTORAGE_URL}/common/oauth2/v2.0/token'
ONEDRIVE_API_URL = '${FAKEOAUTHSTORAGE_URL}/v1.0/'
SETTINGS
        set -x
        cat >> "${RDM_DIR}/.docker-compose.wb.env" <<ENV

ONEDRIVE_PROVIDER_CONFIG_BASE_URL=${FAKEOAUTHSTORAGE_URL}/v1.0
ENV
        ;;
      *)
        echo "Unknown provider: $PROVIDER" >&2
        exit 1
        ;;
    esac
    ;;
  install)
    PROVIDER=${2:?${USAGE}}
    RDM_DIR=${3:?${USAGE}}
    docker compose -f "${FIXTURE_DIR}/compose.yaml" up -d --build
    curl --fail --retry 20 --retry-connrefused --retry-delay 1 \
      --cacert "${FIXTURE_DIR}/.state/server.crt" "${FAKEOAUTHSTORAGE_URL}/"
    cd "$RDM_DIR"
    for service in web api worker wb wb_worker; do
      container=$(docker-compose ps -q "$service")
      docker cp "${FIXTURE_DIR}/.state/server.crt" "${container}:/tmp/fakeoauthstorage-ca.crt"
      docker-compose exec -T "$service" python3 - <<'PY'
import ssl
from pathlib import Path
import certifi

certificate = Path('/tmp/fakeoauthstorage-ca.crt').read_bytes()
bundle = Path(certifi.where())
if certificate not in bundle.read_bytes():
    with bundle.open('ab') as stream:
        stream.write(b'\n' + certificate)
openssl_bundle = Path(ssl.get_default_verify_paths().openssl_cafile)
openssl_bundle.write_bytes(bundle.read_bytes())
PY
    done
    docker-compose restart web api worker wb wb_worker
    ;;
  down)
    docker compose -f "${FIXTURE_DIR}/compose.yaml" down -v
    ;;
  *)
    echo "$USAGE" >&2
    exit 1
    ;;
esac
