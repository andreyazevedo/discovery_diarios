#!/usr/bin/env bash
# Transforma um Mac (ex.: MacBook Pro M3) em worker: ele pega edições da fila pelo coordenador do
# servidor, processa aqui e devolve os atos. Não instala Postgres e não guarda PDFs.
#
# Uso, de dentro do clone do repositório:
#   bash deploy/macos/instalar_worker.sh https://diarios.seudominio.com.br <token>
#
# O token é criado no servidor (`deploy/macos/coordenador.sh <nome>`). Ele fica em
# ~/.config/discovery-diarios/worker.env, legível só pelo seu usuário.
# Variáveis opcionais: PROCESSOS (padrão: nº de núcleos de desempenho), NICE (padrão: 10, para
# não atrapalhar quem está usando a máquina).
#
# A cada início o worker roda `git pull --ff-only`, para ficar na mesma versão do extrator que o
# servidor (o coordenador recusa versões diferentes). Ele roda sempre em segundo plano e espera
# quando a fila está vazia. Parar:   launchctl bootout gui/$(id -u)/br.discovery-diarios.worker
set -euo pipefail

URL="${1:?informe o endereço do coordenador}"
TOKEN="${2:?informe o token desta máquina}"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PROCESSOS="${PROCESSOS:-$(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || sysctl -n hw.physicalcpu)}"
NICE="${NICE:-10}"
ROTULO="br.discovery-diarios.worker"
PLIST="$HOME/Library/LaunchAgents/$ROTULO.plist"
CONF="$HOME/.config/discovery-diarios"
LOGS="$REPO/data/final"

command -v brew >/dev/null || { echo "Instale o Homebrew antes: https://brew.sh"; exit 1; }
BREW="$(brew --prefix)"

echo "== 1/4 pacotes do Homebrew"
brew install tesseract tesseract-lang python@3.12

echo "== 2/4 ambiente Python"
"$BREW/bin/python3.12" -m venv "$REPO/.venv"
"$REPO/.venv/bin/pip" install -q --upgrade pip
"$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt"
(cd "$REPO" && .venv/bin/python -c "from pipeline import extrair; assert extrair.TESSDATA, 'tessdata não encontrado'")

echo "== 3/4 conexão com o coordenador"
mkdir -p "$CONF" && chmod 700 "$CONF"
umask 077
printf 'DIARIOS_COORDENADOR=%q\nDIARIOS_TOKEN=%q\n' "$URL" "$TOKEN" > "$CONF/worker.env"
cat > "$CONF/worker.sh" <<EOF
#!/usr/bin/env bash
# gerado por deploy/macos/instalar_worker.sh
set -a; source "$CONF/worker.env"; set +a
cd "$REPO"
git pull --ff-only -q || echo "aviso: git pull falhou; seguindo com a versão atual"
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/python -m pipeline.worker_remoto --processos $PROCESSOS --continuo
EOF
chmod 700 "$CONF/worker.sh"
umask 022
# teste rápido: o coordenador responde e aceita o token?
(set -a; source "$CONF/worker.env"; set +a; cd "$REPO"; .venv/bin/python - <<'EOF'
import os, socket
from pipeline.worker_remoto import Api
from pipeline.lote import versao_extrator
api = Api(os.environ["DIARIOS_COORDENADOR"], os.environ["DIARIOS_TOKEN"])
st, r = api.post("ola", {"host": socket.gethostname().split(".")[0], "pid": 0, "processos": 0,
                         "versao": versao_extrator()}, tentativas=2)
if st == 409:
    print("aviso: versão diferente do servidor; o worker faz git pull ao iniciar:", r)
elif st != 200:
    raise SystemExit(f"coordenador recusou: HTTP {st} {r}")
else:
    api.post("tchau", {"sessao": r["sessao"]}, tentativas=1)
    print("coordenador ok:", r["sessao"])
EOF
)

echo "== 4/4 worker no launchd ($PROCESSOS processos)"
mkdir -p "$LOGS" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$ROTULO</string>
  <key>ProgramArguments</key><array><string>$CONF/worker.sh</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$BREW/bin:/usr/bin:/bin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>300</integer>
  <key>Nice</key><integer>$NICE</integer>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>$LOGS/worker.log</string>
  <key>StandardErrorPath</key><string>$LOGS/worker.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$ROTULO" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

cat <<EOF

Pronto: o worker já está processando ($PROCESSOS processos, prioridade baixa).
  acompanhar: tail -f $LOGS/worker.log
  pausar:     launchctl bootout gui/\$(id -u)/$ROTULO
  retomar:    launchctl bootstrap gui/\$(id -u) $PLIST
Se a máquina dormir, as edições em andamento voltam sozinhas para a fila depois do prazo da reserva.
EOF
