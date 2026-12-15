"""Baixa os PDFs da amostra do Querido Diário listados em data/raw/amostra_qd/manifesto.json.

Os PDFs não são versionados (≈54 MB); só o manifesto. Uso:
    python3 -m pipeline.baixar_amostra
"""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

DIR = Path(__file__).resolve().parent.parent / "data" / "raw" / "amostra_qd"
UA = "Mozilla/5.0 (prototipo-extrator-diarios)"


def main() -> None:
    manifesto = json.loads((DIR / "manifesto.json").read_text(encoding="utf-8"))
    for item in manifesto:
        destino = DIR / item["arquivo"]
        if destino.exists() and destino.stat().st_size > 0:
            continue
        for tentativa in range(4):
            try:
                req = urllib.request.Request(item["url"], headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=120) as r:
                    destino.write_bytes(r.read())
                print(f"ok  {item['arquivo']}")
                break
            except Exception as e:  # noqa: BLE001
                print(f"erro {item['arquivo']} ({e}); tentativa {tentativa + 1}")
                time.sleep(2 ** tentativa)


if __name__ == "__main__":
    main()
