# Deployment (Jonas' Server)

Der Connector „RemarkableMCP JP“ läuft auf `remarkable.jonas-prade.de` per Docker Compose in `/srv/remarkable-mcp`. Jeder Merge auf `main` geht von selbst live, sobald `lint`, `test` und `build` in `ci.yml` grün sind.

- `docker-compose.yml`: Dienst `remarkable-mcp` (Image `remarkable-mcp:<tag>`) und der Caddy-Sidecar `rm-auth` mit JWT-Prüfung.
- `mcp/Dockerfile`: installiert per `pip` ein festes GitHub-Archiv dieses Repos (`.../archive/<commit>.zip`).
- `smoke.sh`: Prüfung nach dem Start.

## Automatisches Ausrollen

Der Job `deploy` in `.github/workflows/ci.yml` ruft per SSH `update.sh --ssh` auf und übergibt den Commit. Schlägt etwas fehl, läuft die vorige Version weiter, der Lauf wird rot und GitHub schickt eine Mail.

- Neu anstoßen: *Actions → CI → Run workflow* auf `main`.
- Zurück auf einen älteren Stand: den Job `deploy` des älteren Laufs erneut starten oder auf dem Server `./update.sh <commit>`. Der nächste Merge rollt wieder den neuesten Stand aus.
- Anhalten: das Secret `DEPLOY_SSH_KEY` löschen oder die Zeile in `authorized_keys` entfernen.

Der Schlüssel kann auf dem Server nur `update.sh --ssh` starten. Das Skript nimmt nur eine volle Commit-SHA an, die auf `main` liegt. Weil das Repo öffentlich ist, sind es auch die Logs: Dorthin gehen nur die Schrittmeldungen, Einzelheiten stehen auf dem Server in `/srv/remarkable-mcp/update.log`.

### Einmalig einrichten

Auf dem Server, als der Nutzer, der dort Docker bedient:

```bash
cd /srv/remarkable-mcp
[ -w . ] && [ -w docker-compose.yml ] && [ -w mcp/Dockerfile ] && docker ps -q >/dev/null && echo "Rechte passen"
curl -fsSLo update.sh https://raw.githubusercontent.com/JonasPrade/remarkable-mcp/main/deploy/update.sh
chmod +x update.sh
ssh-keygen -t ed25519 -N "" -C "github-actions remarkable-mcp" -f ~/deploy_remarkable
printf '\ncommand="/srv/remarkable-mcp/update.sh --ssh",restrict %s\n' "$(cat ~/deploy_remarkable.pub)" >> ~/.ssh/authorized_keys
```

In GitHub unter *Settings → Environments* die Environment `production` anlegen, *Deployment branches* auf `main` beschränken und diese Secrets eintragen:

| Secret | Wert |
| --- | --- |
| `DEPLOY_SSH_HOST` | Adresse des Servers |
| `DEPLOY_SSH_USER` | Ausgabe von `whoami` |
| `DEPLOY_SSH_KEY` | Ausgabe von `cat ~/deploy_remarkable` |
| `DEPLOY_SSH_HOST_KEY` | Ausgabe von `cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub` |
| `DEPLOY_SSH_PORT` | nur nötig, wenn SSH nicht auf Port 22 läuft |

Danach den Schlüssel auf dem Server löschen: `rm ~/deploy_remarkable ~/deploy_remarkable.pub`.

## Update von Hand

```bash
cd /srv/remarkable-mcp
./update.sh            # neuester Stand von main
./update.sh 02ccf3a    # bestimmter Commit, Branch oder Tag
```

Das Skript löst den Ref auf einen Commit auf, trägt ihn in `mcp/Dockerfile` und den Image-Tag `jp-<commit>` in `docker-compose.yml` ein, baut das Image, startet neu und führt `smoke.sh` aus. Schlägt ein Schritt fehl, setzt es beide Dateien zurück und startet die vorige Version wieder. Die vorigen Fassungen liegen danach als `*.prev` daneben. Images `jp-<commit>`, die älter als die vorige Version sind, werden entfernt.

Das Skript auf dem Server ersetzt sich nicht selbst. Weicht es vom ausgerollten Stand ab, zeigt der Deploy-Lauf eine Warnung. Aktualisieren:

```bash
cd /srv/remarkable-mcp
curl -fsSLo update.sh https://raw.githubusercontent.com/JonasPrade/remarkable-mcp/main/deploy/update.sh
chmod +x update.sh
```

Braucht der Nutzer für Docker `sudo`, das ganze Skript mit `sudo ./update.sh` aufrufen.

Hinweis: `pip install` im Dockerfile beachtet `uv.lock` nicht. Jeder Neubau holt die neuesten Abhängigkeiten innerhalb der Grenzen aus `pyproject.toml`.
