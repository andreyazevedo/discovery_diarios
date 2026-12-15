#!/usr/bin/env bash
# Liga o coordenador no servidor (Mac mini) para outras máquinas ajudarem a processar a fila.
#
# O Postgres continua fechado (só conexões locais). Quem fala com a rede é só o coordenador, uma
# API HTTP com token por máquina (pipeline/coordenador.py). Este script:
#   1. instala um agente do launchd que mantém `pipeline.coordenador servir` sempre no ar,
#      ouvindo só em 127.0.0.1:8765;
#   2. publica essa porta com HTTPS por um túnel da Cloudflare (cloudflared), sem abrir porta no
#      roteador. Serve para o MacBook em casa e para colaboradores fora da rede:
#        - DOMINIO=diarios.seudominio.com.br: túnel nomeado, endereço fixo (precisa de um domínio
#          na sua conta Cloudflare; na 1ª vez abre o navegador para autorizar);
#        - sem DOMINIO: túnel rápido (*.trycloudflare.com), sem conta, mas o endereço muda a cada
#          reinício do túnel. Bom para testar.
#   3. cria tokens para as máquinas passadas como argumento (cada uma precisa do seu).
#
# Uso, de dentro do clone, depois de `deploy/macos/instalar.sh`:
#   DOMINIO=diarios.seudominio.com.br bash deploy/macos/coordenador.sh macbook ana
#   bash deploy/macos/coordenador.sh macbook             # túnel rápido, endereço provisório
#   REDE_LOCAL=1 bash deploy/macos/coordenador.sh        # também em http://zorua.local:8765 (sem HTTPS)
#
# Depois: `.venv/bin/python -m pipeline.coordenador token revogar <nome>` corta uma máquina, e
# `.venv/bin/python -m pipeline.status --vigiar` mostra quem está processando e quanto.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PORTA="${PORTA:-8765}"
ROTULO="br.discovery-diarios.coordenador"
PLIST="$HOME/Library/LaunchAgents/$ROTULO.plist"
LOGS="$REPO/data/final"
BREW="$(brew --prefix)"
DSN="${DIARIOS_DSN:-postgresql://$(whoami)@localhost/diarios}"
OUVIR=127.0.0.1
[[ "${REDE_LOCAL:-0}" == 1 ]] && OUVIR=0.0.0.0
[[ -x "$REPO/.venv/bin/python" ]] || { echo "Rode antes: bash deploy/macos/instalar.sh"; exit 1; }

echo "== 1/3 coordenador no launchd ($OUVIR:$PORTA)"
mkdir -p "$LOGS" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$ROTULO</string>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>ProgramArguments</key>
  <array>
    <string>$REPO/.venv/bin/python</string><string>-m</string><string>pipeline.coordenador</string>
    <string>servir</string><string>--host</string><string>$OUVIR</string><string>--porta</string><string>$PORTA</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>DIARIOS_DSN</key><string>$DSN</string>
    <key>PATH</key><string>$BREW/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/coordenador.log</string>
  <key>StandardErrorPath</key><string>$LOGS/coordenador.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$ROTULO" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
for i in $(seq 1 20); do curl -s -o /dev/null "http://127.0.0.1:$PORTA/" && break; sleep 1; done

echo "== 2/3 HTTPS pelo túnel da Cloudflare"
brew install cloudflared
CF="$BREW/bin/cloudflared"
ROTULO_T="br.discovery-diarios.tunel"
PLIST_T="$HOME/Library/LaunchAgents/$ROTULO_T.plist"
# Configuração própria deste túnel. Sem --config o cloudflared lê ~/.cloudflared/config.yml, e um
# arquivo deixado ali por outro túnel (outro id, outras regras de ingress) derruba este ou faz
# tudo responder 404.
CONF_T="$HOME/.cloudflared/diarios.yml"
mkdir -p "$HOME/.cloudflared" && chmod 700 "$HOME/.cloudflared"
printf 'no-autoupdate: true\n' > "$CONF_T"
if [[ -n "${DOMINIO:-}" ]]; then
  [[ -f "$HOME/.cloudflared/cert.pem" ]] || "$CF" tunnel login
  CRED_T="$HOME/.cloudflared/diarios.json"
  if ! "$CF" tunnel --config "$CONF_T" info diarios >/dev/null 2>&1; then
    "$CF" tunnel --config "$CONF_T" create --credentials-file "$CRED_T" diarios
  fi
  [[ -f "$CRED_T" ]] || { echo "O túnel 'diarios' já existe na conta, mas falta a credencial $CRED_T nesta máquina."; exit 1; }
  ID_T="$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["TunnelID"])' "$CRED_T")"
  "$CF" tunnel --config "$CONF_T" route dns --overwrite-dns "$ID_T" "$DOMINIO"
  cat > "$CONF_T" <<EOF
tunnel: $ID_T
credentials-file: $CRED_T
no-autoupdate: true
ingress:
  - hostname: $DOMINIO
    service: http://127.0.0.1:$PORTA
  - service: http_status:404
EOF
  ARGS_T="<string>tunnel</string><string>--config</string><string>$CONF_T</string><string>run</string>"
  URL="https://$DOMINIO"
else
  ARGS_T="<string>tunnel</string><string>--config</string><string>$CONF_T</string><string>--url</string><string>http://127.0.0.1:$PORTA</string>"
fi
: > "$LOGS/tunel.log"
cat > "$PLIST_T" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$ROTULO_T</string>
  <key>ProgramArguments</key><array><string>$CF</string>$ARGS_T</array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/tunel.log</string>
  <key>StandardErrorPath</key><string>$LOGS/tunel.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$ROTULO_T" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_T"
if [[ -z "${DOMINIO:-}" ]]; then
  URL=""
  for i in $(seq 1 30); do
    URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOGS/tunel.log" | tail -1 || true)"
    [[ -n "$URL" ]] && break; sleep 1
  done
  URL="${URL:-(veja o endereço em $LOGS/tunel.log)}"
  echo "aviso: endereço provisório; muda quando o túnel reinicia (use DOMINIO=... para um fixo)"
fi

echo "== 3/3 tokens"
for nome in "$@"; do
  (cd "$REPO" && DIARIOS_DSN="$DSN" .venv/bin/python -m pipeline.coordenador token criar "$nome")
done

cat <<EOF

Coordenador no ar. Endereço para os workers: $URL
  log:        tail -f $LOGS/coordenador.log
  máquinas:   cd $REPO && DIARIOS_DSN=$DSN .venv/bin/python -m pipeline.status --vigiar
  novo token: cd $REPO && DIARIOS_DSN=$DSN .venv/bin/python -m pipeline.coordenador token criar <nome>
Em cada máquina que vai ajudar:
  git clone https://github.com/andreyazevedo/discovery_diarios && cd discovery_diarios
  bash deploy/macos/instalar_worker.sh $URL <token>
EOF
