"""Métricas de qualidade da segmentação.

1. SIGPub com bookmarks (WeasyPrint): os bookmarks de nível 2 são um gabarito independente
   (um por publicação, "ÓRGÃO" + "TÍTULO"). Comparamos contagem e alinhamento.
2. Para todos: preenchimento de campos e alertas por segmentador.
"""
from __future__ import annotations

import difflib
import json
import sqlite3
import sys
from pathlib import Path

from .run import FINAL, INT
from .segmentar import _compacto


def gabarito_bookmarks(con, verbose=False) -> list[dict]:
    out = []
    for (arq,) in con.execute("select arquivo_original from diarios where segmentador='sigpub' and n_bookmarks>0"):
        meta = json.loads((INT / Path(arq).stem / "meta.json").read_text(encoding="utf-8"))
        gab = [_compacto(t) for n, t, _ in meta["toc"] if n == 2]
        rows = con.execute("select orgao, entidade_cabecalho, rotulo_original from atos where arquivo_original=? "
                           "order by id_ato", (arq,)).fetchall()
        seg = [_compacto((o or "") + r) for o, e, r in rows]
        sm = difflib.SequenceMatcher(a=gab, b=seg, autojunk=False)
        iguais = sum(b.size for b in sm.get_matching_blocks())
        # casamento "frouxo": o texto do bookmark está contido no cabeçalho segmentado ou vice-versa
        frouxo = 0
        for g, s in zip(gab, seg):
            if g and s and (g in s or s in g):
                frouxo += 1
        out.append(dict(arquivo=arq, publicacoes_gabarito=len(gab), atos_segmentados=len(rows),
                        cabecalho_identico=iguais, cabecalho_compativel_posicional=frouxo))
        if verbose:
            for op, a1, a2, b1, b2 in sm.get_opcodes():
                if op != "equal":
                    print(op, gab[a1:a2][:4], "=>", seg[b1:b2][:4])
    return out


if __name__ == "__main__":
    con = sqlite3.connect(FINAL / "atos.sqlite")
    for r in gabarito_bookmarks(con, verbose="-v" in sys.argv):
        print(r)
