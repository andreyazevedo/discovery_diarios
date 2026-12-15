#!/usr/bin/env bash
# Instala a coleta em escala num Mac (testado para Apple Silicon e Intel com Homebrew).
#
# O que faz, nesta ordem (pode rodar de novo sem estragar nada):
#   1. instala Postgres 16, Tesseract (com português) e Python 3.12 pelo Homebrew;
#   2. cria o banco `diarios` e, se for passado um dump, restaura a fila e os atos já coletados;
#   3. cria um venv em .venv com as dependências do pipeline;
#   4. instala um agente do launchd que roda `pipeline.agendado` todo dia às 6h
#      (e uma vez logo após a instalação, para esvaziar a fila que veio no dump).
#
# Uso, de dentro do clone do repositório:
#   bash deploy/macos/instalar.sh                        # banco vazio
#   bash deploy/macos/instalar.sh ~/Downloads/diarios_postgres.dump   # continua de onde parou
#
# Variáveis opcionais: WORKERS (padrão: nº de núcleos de desempenho), HORA (padrão: 6).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DUMP="${1:-}"
HORA="${HORA:-6}"
WORKERS="${WORKERS:-$(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || sysctl -n hw.physicalcpu)}"
ROTULO="br.discovery-diarios.agendado"
PLIST="$HOME/Library/LaunchAgents/$ROTULO.plist"
LOGS="$REPO/data/final"

command -v brew >/dev/null || { echo "Instale o Homebrew antes: https://brew.sh"; exit 1; }
BREW="$(brew --prefix)"

echo "== 1/4 pacotes do Homebrew"
brew install postgresql@16 tesseract tesseract-lang python@3.12
brew services start postgresql@16
PG="$BREW/opt/postgresql@16/bin"
for i in $(seq 1 20); do "$PG/pg_isready" -q && break; sleep 1; done

echo "== 2/4 banco"
"$PG/createdb" diarios 2>/dev/null || echo "(banco diarios já existe)"
DSN="postgresql://$(whoami)@localhost/diarios"
if [[ -n "$DUMP" ]]; then
  echo "restaurando $DUMP (substitui o que houver no banco)"
  "$PG/pg_restore" --clean --if-exists --no-owner -d diarios "$DUMP"
  # edições que estavam em processamento quando o dump foi feito voltam para a fila
  "$PG/psql" -q -d diarios -c "UPDATE edicoes SET status='pendente' WHERE status='processando'"
fi

echo "== 3/4 ambiente Python"
"$BREW/bin/python3.12" -m venv "$REPO/.venv"
"$REPO/.venv/bin/pip" install -q --upgrade pip
"$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
(cd "$REPO" && DIARIOS_DSN="$DSN" .venv/bin/python -c "from pipeline import db, extrair; db.cria_esquema(); \
  assert extrair.TESSDATA, 'tessdata não encontrado'; print('esquema ok; tessdata em', extrair.TESSDATA)")

echo "== 4/4 agendamento (launchd)"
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
    <string>$REPO/.venv/bin/python</string><string>-m</string><string>pipeline.agendado</string>
    <string>--workers</string><string>$WORKERS</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>DIARIOS_DSN</key><string>$DSN</string>
    <key>PATH</key><string>$BREW/bin:/usr/bin:/bin</string>
  </dict>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>$HORA</integer><key>Minute</key><integer>0</integer></dict>
  <key>RunAtLoad</key><true/>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>5</integer>
  <key>StandardOutPath</key><string>$LOGS/agendado.log</string>
  <key>StandardErrorPath</key><string>$LOGS/agendado.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$ROTULO" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

cat <<EOF

Pronto. A primeira rodada já começou em segundo plano ($WORKERS workers).
  acompanhar:  tail -f $LOGS/agendado.log
  situação:    cd $REPO && DIARIOS_DSN=$DSN .venv/bin/python -m pipeline.relatorio_lote | head -40
  parar:       launchctl bootout gui/\$(id -u)/$ROTULO
Para não dormir durante a rodada: Ajustes do Sistema > Energia > "Impedir repouso automático".
EOF
