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
#          ./update.sh --ssh          Zwangskommando des Deploy-Schlüssels von
#                                     GitHub Actions (docs/deployment.md)
#
# Mit --ssh kommt der Commit aus SSH_ORIGINAL_COMMAND. Angenommen wird nur eine
# volle SHA, die auf main liegt. An GitHub gehen nur die Schrittmeldungen, weil
# die Logs dort öffentlich sind; alles andere steht in update.log.
#
# Der Ref wird auf einen Commit aufgelöst, damit das Image reproduzierbar ist.
# Schlägt Bauen, Start oder Smoke-Test fehl, werden Dockerfile und Compose-Datei
# zurückgesetzt und die vorige Version wieder gestartet.

set -euo pipefail

REPO="${REMARKABLE_MCP_REPO:-JonasPrade/remarkable-mcp}"
SERVICE="${REMARKABLE_MCP_SERVICE:-remarkable-mcp}"
IMAGE="remarkable-mcp"
REF="${1:-main}"
VIA_SSH=0
if [[ "$REF" == "--ssh" ]]; then
    VIA_SSH=1
    REF="${SSH_ORIGINAL_COMMAND:-}"
fi

cd "${REMARKABLE_MCP_DIR:-$(dirname "$(readlink -f "$0")")}"

COMPOSE_FILE="docker-compose.yml"
DOCKERFILE="mcp/Dockerfile"

# Bei --ssh zeigt fd 3 auf die Verbindung zu GitHub. Reißt sie ab, läuft das
# Update trotzdem zu Ende.
say() {
    printf '%s\n' "$*"
    [[ $VIA_SSH -eq 0 ]] || printf '%s\n' "$*" >&3 || true
}
log() { say "==> $*"; }
fail() { say "FEHLER: $*" >&2; }
die() { fail "$*"; exit 1; }

# Vor dem Umlenken, damit ein zweiter Aufruf das Log des ersten nicht leert.
exec 9>.update.lock
if ! flock -n 9; then
    printf 'FEHLER: Ein anderes Update läuft gerade\n' >&2
    exit 1
fi

if [[ $VIA_SSH -eq 1 ]]; then
    trap '' PIPE
    exec 3>&1 >update.log 2>&1
    [[ "$REF" =~ ^[0-9a-f]{40}$ ]] || die "Erwartet wird eine volle Commit-SHA"
fi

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
if [[ $VIA_SSH -eq 1 ]]; then
    # GitHub liefert unter dem Repo auch Commits aus fremden Forks aus.
    # "identical" und "behind" heißen: Der Commit ist in main enthalten.
    compare="$(curl -fsSL "https://api.github.com/repos/${REPO}/compare/main...${sha}?per_page=1")" \
        || die "Abgleich mit main fehlgeschlagen"
    grep -qE '"status": *"(identical|behind)"' <<<"$compare" || die "$sha liegt nicht auf main"
fi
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
    if docker compose up -d; then
        fail "Update abgebrochen, $current_tag ist wieder gestartet."
    else
        fail "Update abgebrochen, und $current_tag startet nicht. Bitte auf dem Server nachsehen."
    fi
    [[ $VIA_SSH -eq 0 ]] || say "Einzelheiten auf dem Server in $(pwd)/update.log"
}
trap 'rc=$?; [[ $rc -eq 0 ]] || rollback' EXIT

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

trap - EXIT
log "Fertig: ${IMAGE}:${new_tag} läuft. Altes Image ${IMAGE}:${current_tag} bleibt für einen Rücksprung erhalten."

# Ältere selbst gebaute Images entfernen, sonst füllt jeder Merge die Platte.
docker image ls "$IMAGE" --format '{{.Tag}}' | { grep -E '^jp-[0-9a-f]{7}$' || true; } \
    | while read -r tag; do
        [[ "$tag" == "$new_tag" || "$tag" == "$current_tag" ]] \
            || docker image rm "${IMAGE}:${tag}" || true
    done

# Dieses Skript ersetzt sich nicht selbst, es meldet nur, wenn es veraltet ist.
if curl -fsSL "https://raw.githubusercontent.com/${REPO}/${sha}/deploy/update.sh" \
    | { ! cmp -s - "$0"; }; then
    say "::warning::update.sh auf dem Server weicht von deploy/update.sh ab, siehe docs/deployment.md"
fi
