"""Painel de texto do processamento distribuído: máquinas ativas, vazão e fila.

Uso:
  python3 -m pipeline.status            # uma vez
  python3 -m pipeline.status --vigiar   # atualiza a cada 30 s
"""

from __future__ import annotations

import argparse
import time

from . import db

MAQUINAS = """
WITH ativos AS (
  SELECT host, sum(processos) AS processos, string_agg(DISTINCT versao, ',') AS versoes, max(visto_em) AS visto
  FROM workers WHERE encerrado_em IS NULL AND visto_em > now() - interval '2 minutes'
  GROUP BY host
), feitos AS (
  SELECT split_part(worker, ':', 1) AS host,
         count(*) FILTER (WHERE processado_em > now() - interval '15 minutes') AS em_15min,
         count(*) FILTER (WHERE processado_em > now() - interval '1 hour') AS em_1h,
         round(avg(seg_processo) FILTER (WHERE processado_em > now() - interval '1 hour')::numeric, 1) AS seg_medio,
         count(*) FILTER (WHERE status = 'processando') AS agora,
         count(*) FILTER (WHERE status = 'erro' AND atualizado_em > now() - interval '1 hour') AS erros_1h
  FROM edicoes WHERE worker IS NOT NULL GROUP BY 1
)
SELECT coalesce(a.host, f.host) AS maquina, coalesce(a.processos, 0) AS processos,
       CASE WHEN a.host IS NULL THEN 'parada' ELSE 'ativa' END AS situacao,
       coalesce(f.agora, 0) AS em_andamento, coalesce(f.em_15min, 0) AS feitos_15min,
       round(coalesce(f.em_1h, 0) / 60.0, 1) AS por_min_1h, f.seg_medio, coalesce(f.erros_1h, 0) AS erros_1h,
       a.versoes AS versao
FROM ativos a FULL JOIN feitos f ON f.host = a.host
WHERE a.host IS NOT NULL OR f.em_1h > 0
ORDER BY 1
"""

FILA = """
SELECT count(*) FILTER (WHERE status = 'pendente') AS pendentes,
       count(*) FILTER (WHERE status = 'processando') AS processando,
       count(*) FILTER (WHERE status = 'processando' AND lease_ate < now()) AS reservas_vencidas,
       count(*) FILTER (WHERE status = 'processado') AS processados,
       count(*) FILTER (WHERE status = 'erro') AS erros,
       count(*) FILTER (WHERE processado_em > now() - interval '15 minutes') AS feitos_15min
FROM edicoes
"""


def tabela(linhas: list[dict]) -> str:
    if not linhas:
        return "(nenhuma máquina ativa)"
    cols = list(linhas[0])
    larg = {c: max(len(c), *(len(str(r[c] if r[c] is not None else "")) for r in linhas)) for c in cols}
    out = ["  ".join(c.ljust(larg[c]) for c in cols)]
    out += ["  ".join(str(r[c] if r[c] is not None else "").ljust(larg[c]) for c in cols) for r in linhas]
    return "\n".join(out)


def mostra() -> None:
    with db.conecta() as con:
        maq = con.execute(MAQUINAS).fetchall()
        fila = con.execute(FILA).fetchone()
    print(time.strftime("%H:%M:%S"), "\n")
    print(tabela(maq), "\n")
    vazao = fila["feitos_15min"] / 15
    eta = f"{fila['pendentes'] / vazao / 60:.1f} h" if vazao else "—"
    print(f"fila: {fila['pendentes']} pendentes, {fila['processando']} em andamento "
          f"({fila['reservas_vencidas']} com reserva vencida), {fila['processados']} processados, "
          f"{fila['erros']} com erro")
    print(f"vazão total (15 min): {vazao:.1f} edições/min; fila acaba em ~{eta}")
    versoes = {v for r in maq if r["versao"] for v in r["versao"].split(",")}
    if len(versoes) > 1:
        print(f"ATENÇÃO: máquinas com versões diferentes do extrator ({', '.join(sorted(versoes))}); "
              "rode `git pull` em todas")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vigiar", action="store_true")
    args = ap.parse_args()
    while True:
        mostra()
        if not args.vigiar:
            break
        time.sleep(30)
        print("\n" + "-" * 60)


if __name__ == "__main__":
    main()
