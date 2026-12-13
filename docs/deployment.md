# Deployment (Jonas' Server)

Der Connector „RemarkableMCP JP“ läuft auf `remarkable.jonas-prade.de` per Docker Compose in `/srv/remarkable-mcp`. Ein Merge auf `main` geht nicht von selbst live.

- `docker-compose.yml`: Dienst `remarkable-mcp` (Image `remarkable-mcp:<tag>`) und der Caddy-Sidecar `rm-auth` mit JWT-Prüfung.
- `mcp/Dockerfile`: installiert per `pip` ein festes GitHub-Archiv dieses Repos (`.../archive/<commit>.zip`).
- `smoke.sh`: Prüfung nach dem Start.

## Update

```bash
cd /srv/remarkable-mcp
./update.sh            # neuester Stand von main
./update.sh 02ccf3a    # bestimmter Commit, Branch oder Tag
```

Das Skript löst den Ref auf einen Commit auf, trägt ihn in `mcp/Dockerfile` und den Image-Tag `jp-<commit>` in `docker-compose.yml` ein, baut das Image, startet neu und führt `smoke.sh` aus. Schlägt ein Schritt fehl, setzt es beide Dateien zurück und startet die vorige Version wieder. Die vorigen Fassungen liegen danach als `*.prev` daneben.

Das Skript selbst einmalig holen oder aktualisieren:

```bash
cd /srv/remarkable-mcp
curl -fsSLo update.sh https://raw.githubusercontent.com/JonasPrade/remarkable-mcp/main/deploy/update.sh
chmod +x update.sh
```

Braucht der Nutzer für Docker `sudo`, das ganze Skript mit `sudo ./update.sh` aufrufen.

Hinweis: `pip install` im Dockerfile beachtet `uv.lock` nicht. Jeder Neubau holt die neuesten Abhängigkeiten innerhalb der Grenzen aus `pyproject.toml`.
