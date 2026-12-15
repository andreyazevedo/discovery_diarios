"""Rodada agendada: descobre as edições novas e processa a fila. Feito para cron/systemd.

Cada execução:
  1. consulta no Querido Diário os dias que faltam desde --inicio (padrão: 90 dias atrás)
     e sempre os últimos --sobreposicao dias (o QD raspa edições com atraso);
  2. processa tudo o que estiver pendente (e os erros que ainda têm tentativas).
Se a API cair no meio, os dias que falharam ficam para a próxima execução.
Um arquivo de trava impede duas execuções ao mesmo tempo.

Exemplo de crontab (todo dia às 6h, horário de Brasília):
  CRON_TZ=America/Sao_Paulo
  0 6 * * * cd /caminho/discovery_diarios && DIARIOS_DSN=postgresql://... \
            python3 -m pipeline.agendado >> data/final/agendado.log 2>&1
"""

from __future__ import annotations

import argparse
import fcntl
import subprocess
import sys
from datetime import date, timedelta

from .run import RAIZ


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inicio", default=(date.today() - timedelta(days=90)).isoformat())
    ap.add_argument("--sobreposicao", type=int, default=7)
    ap.add_argument("--workers-api", type=int, default=4)
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    trava = open(RAIZ / "data/.agendado.lock", "w")
    try:
        fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("outra rodada agendada ainda está em execução; saindo")
        return

    ontem = (date.today() - timedelta(days=1)).isoformat()
    py = [sys.executable, "-m"]
    etapas = [
        py + ["pipeline.coletar", "qd", "--desde", args.inicio, "--ate", ontem,
              "--sobreposicao", str(args.sobreposicao), "--workers", str(args.workers_api)],
        py + ["pipeline.lote", "--workers", str(args.workers)],
    ]
    for cmd in etapas:
        print("$", " ".join(cmd[1:]), flush=True)
        # a descoberta pode falhar em parte (API instável): o lote roda mesmo assim
        subprocess.run(cmd, cwd=RAIZ, check=False)


if __name__ == "__main__":
    main()
