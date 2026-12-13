#!/usr/bin/env bash
# Rollt eine neue Version des reMarkable-MCP auf dem Server aus.
#
# Erwartet das Docker-Compose-Verzeichnis (z. B. /srv/remarkable-mcp) mit
#   docker-compose.yml   Dienst "remarkable-mcp", image: remarkable-mcp:<tag>
#   mcp/Dockerfile       pip install ".../remarkable-mcp/archive/<ref>.zip"
#   smoke.sh             optional, wird nach dem Start ausgeführt
#
# Aufruf:  ./update.sh [git-ref]      (Standard: main)
#          ./update.sh 02ccf3a        Commit, Branch oder Tag
#
# Der Ref wird auf einen Commit aufgelöst, damit das Image reproduzierbar ist.
# Schlägt Bauen, Start oder Smoke-Test fehl, werden Dockerfile und Compose-Datei
# zurückgesetzt und die vorige Version wieder gestartet.

set -euo pipefail

REPO="${REMARKABLE_MCP_REPO:-JonasPrade/remarkable-mcp}"
SERVICE="${REMARKABLE_MCP_SERVICE:-remarkable-mcp}"
IMAGE="remarkable-mcp"
REF="${1:-main}"

cd "${REMARKABLE_MCP_DIR:-$(dirname "$(readlink -f "$0")")}"

COMPOSE_FILE="docker-compose.yml"
DOCKERFILE="mcp/Dockerfile"

log() { printf '==> %s\n' "$*"; }
die() { printf 'FEHLER: %s\n' "$*" >&2; exit 1; }

[[ -f "$COMPOSE_FILE" ]] || die "$COMPOSE_FILE fehlt in $(pwd)"
[[ -f "$DOCKERFILE" ]] || die "$DOCKERFILE fehlt in $(pwd)"
grep -q "remarkable-mcp/archive/.*\.zip" "$DOCKERFILE" \
    || die "$DOCKERFILE enthält keine Zeile mit remarkable-mcp/archive/<ref>.zip"
grep -qE "image: *${IMAGE}:" "$COMPOSE_FILE" \
    || die "$COMPOSE_FILE enthält kein image: ${IMAGE}:<tag>"

current_tag="$(grep -oE "image: *${IMAGE}:[^[:space:]]+" "$COMPOSE_FILE" | head -n1 | sed 's/.*://')"

log "Löse '$REF' in $REPO auf"
sha="$(curl -fsSL -H 'Accept: application/vnd.github.sha' \
    "https://api.github.com/repos/${REPO}/commits/${REF}")" \
    || die "Ref '$REF' nicht gefunden"
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || die "Unerwartete Antwort beim Auflösen von '$REF': $sha"
short="${sha:0:7}"
new_tag="jp-${short}"

if [[ "$current_tag" == "$new_tag" ]]; then
    log "Läuft bereits auf $new_tag, nichts zu tun"
    exit 0
fi
log "Aktuell: ${current_tag}  →  neu: ${new_tag} (${sha})"

cp "$COMPOSE_FILE" "$COMPOSE_FILE.prev"
cp "$DOCKERFILE" "$DOCKERFILE.prev"

rolled_back=0
rollback() {
    [[ $rolled_back -eq 0 ]] || return 0
    rolled_back=1
    log "Rolle zurück auf $current_tag"
    cp "$COMPOSE_FILE.prev" "$COMPOSE_FILE"
    cp "$DOCKERFILE.prev" "$DOCKERFILE"
    docker compose up -d || true
}
trap 'rc=$?; if [[ $rc -ne 0 ]]; then rollback; printf "FEHLER: Update abgebrochen, %s läuft wieder.\n" "$current_tag" >&2; fi' EXIT

sed -i -E "s#(remarkable-mcp/archive/)[^\"' ]+\.zip#\1${sha}.zip#" "$DOCKERFILE"
sed -i -E "s#(image: *${IMAGE}:)[^[:space:]]+#\1${new_tag}#" "$COMPOSE_FILE"

log "Baue ${IMAGE}:${new_tag}"
docker build --pull -t "${IMAGE}:${new_tag}" mcp/

log "Starte neu"
docker compose up -d

log "Warte auf den Container"
running=""
for _ in $(seq 1 30); do
    running="$(docker inspect -f '{{.State.Running}}' "$SERVICE" 2>/dev/null || true)"
    [[ "$running" == "true" ]] && break
    sleep 1
done
[[ "$running" == "true" ]] || die "Container $SERVICE läuft nicht"

if [[ -x ./smoke.sh ]]; then
    log "Smoke-Test"
    sleep "${REMARKABLE_MCP_SMOKE_DELAY:-3}"
    ./smoke.sh
fi

log "Fertig: ${IMAGE}:${new_tag} läuft. Altes Image ${IMAGE}:${current_tag} bleibt für einen Rücksprung erhalten."
