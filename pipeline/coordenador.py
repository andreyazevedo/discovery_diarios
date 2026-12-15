"""Coordenador: API HTTP que deixa outras máquinas processarem a fila sem acesso ao Postgres.

Roda no servidor (Mac mini), ao lado do Postgres, que continua aceitando só conexões locais.
Os workers remotos (`pipeline.worker_remoto`) pedem uma edição, baixam o PDF direto da origem,
processam e devolvem diário + atos; quem grava no banco é o coordenador, com as mesmas regras do
lote local (reserva com prazo, só o dono grava, PDFs não guardados em lugar nenhum).

Cada máquina tem um token próprio (o banco guarda só o sha256; dá para revogar). O token vai no
cabeçalho `Authorization: Bearer ...`. Para fora da rede local, publique a porta com um túnel
HTTPS da Cloudflare (cloudflared; ver deploy/macos/coordenador.sh) em vez de abrir porta no
roteador.

O coordenador recusa worker com versão do extrator diferente da sua (HTTP 409), para a base não
misturar resultados de versões diferentes: atualize o worker com `git pull`.

Uso (no servidor):
  python3 -m pipeline.coordenador token criar macbook      # mostra o token uma única vez
  python3 -m pipeline.coordenador token listar
  python3 -m pipeline.coordenador token revogar macbook
  python3 -m pipeline.coordenador servir --porta 8765

API (JSON; corpo pode vir com Content-Encoding: gzip):
  POST /v1/ola        {host, processos, versao}      -> {sessao, versao, tempo_limite}
  POST /v1/batimento  {sessao}                        -> {}
  POST /v1/reservar   {sessao, processo}              -> {edicao} ou 204 (fila vazia)
  POST /v1/renovar    {id, dono, download}            -> {}
  POST /v1/concluir   {id, dono, diario, atos}        -> {} ou 409 (reserva perdida)
  POST /v1/falhar     {id, dono, erro}                -> {}
  POST /v1/tchau      {sessao}                        -> {}
  GET  /v1/status                                     -> máquinas e fila
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import secrets
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db
from .lote import PerdeuReserva, grava, pega_proxima, registra_download, versao_extrator

MAX_CORPO = 200 * 1024 * 1024  # um diário de ~600 páginas com OCR dá alguns MB de texto
_local = threading.local()


def _con():
    c = getattr(_local, "con", None)
    if c is None or c.closed:
        c = _local.con = db.conecta()
    return c


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _json_padrao(o):
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, Decimal):  # round(...)::numeric nas consultas do status
        return float(o)
    raise TypeError(type(o))


class Coordenador(BaseHTTPRequestHandler):
    server_version = "diarios-coordenador/1"
    versao = ""
    nome = None
    colunas_diario: frozenset = frozenset()
    tempo_limite = 900
    max_tentativas = 3

    # ------------------------------------------------------------ infraestrutura
    def log_message(self, fmt, *a):  # um log curto por requisição relevante
        if not self.path.startswith(("/v1/batimento", "/v1/renovar")):
            print(f"{self.address_string()} {self.nome or '-'} {fmt % a}", flush=True)

    def _responde(self, codigo: int, corpo: dict | None = None) -> None:
        dados = json.dumps(corpo or {}, ensure_ascii=False, default=_json_padrao).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if len(dados) > 4096 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            dados = gzip.compress(dados)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        if codigo != 204:
            self.wfile.write(dados)

    def _autentica(self) -> bool:
        self.nome = None
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            self._responde(401, {"erro": "token ausente"})
            return False
        con = _con()
        r = con.execute("UPDATE tokens_api SET usado_em = now() WHERE sha256 = %s AND revogado_em IS NULL "
                        "RETURNING nome", (_hash(auth[7:].strip()),)).fetchone()
        con.commit()
        if not r:
            self._responde(401, {"erro": "token inválido ou revogado"})
            return False
        self.nome = r["nome"]
        return True

    def _corpo(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_CORPO:
            raise ValueError("corpo grande demais")
        dados = self.rfile.read(n) if n else b"{}"
        if self.headers.get("Content-Encoding") == "gzip":
            dados = gzip.decompress(dados)
        return json.loads(dados or b"{}")

    def _dono_valido(self, dono: str) -> bool:
        # o dono de uma reserva remota é "<token>/<host>:<pid>": um token não mexe na reserva de outro
        return isinstance(dono, str) and dono.startswith(self.nome + "/")

    # ------------------------------------------------------------ rotas
    def do_GET(self):
        self.nome = None
        if self.path != "/v1/status":
            return self._responde(404, {"erro": "rota desconhecida"})
        if not self._autentica():
            return
        from .status import FILA, MAQUINAS
        con = _con()
        maq = con.execute(MAQUINAS).fetchall()
        fila = con.execute(FILA).fetchone()
        con.commit()
        self._responde(200, {"maquinas": maq, "fila": fila, "versao": self.versao})

    def do_POST(self):
        self.nome = None
        if not self._autentica():
            return
        try:
            corpo = self._corpo()
        except Exception as e:  # noqa: BLE001
            return self._responde(400, {"erro": f"corpo inválido: {e}"})
        rota = getattr(self, "_" + self.path.removeprefix("/v1/").replace("/", "_"), None)
        if rota is None:
            return self._responde(404, {"erro": "rota desconhecida"})
        con = _con()
        try:
            rota(con, corpo)
        except Exception as e:  # noqa: BLE001
            con.rollback()
            self._responde(500, {"erro": f"{type(e).__name__}: {e}"[:500]})

    def _ola(self, con, c):
        if c.get("versao") != self.versao:
            return self._responde(409, {"erro": "versão do extrator diferente; rode `git pull` no worker",
                                        "versao_servidor": self.versao, "versao_worker": c.get("versao")})
        sessao = f"{self.nome}/{c['host']}:{c.get('pid', 0)}"
        con.execute("""INSERT INTO workers (id, host, processos, versao) VALUES (%s, %s, %s, %s)
                       ON CONFLICT (id) DO UPDATE SET visto_em=now(), encerrado_em=NULL,
                       processos=EXCLUDED.processos, versao=EXCLUDED.versao""",
                    (sessao, f"{self.nome}/{c['host']}", int(c.get("processos", 1)), self.versao))
        con.commit()
        self._responde(200, {"sessao": sessao, "versao": self.versao, "tempo_limite": self.tempo_limite})

    def _batimento(self, con, c):
        if not self._dono_valido(c.get("sessao")):
            return self._responde(403, {"erro": "sessão de outro token"})
        con.execute("UPDATE workers SET visto_em=now() WHERE id=%s", (c["sessao"],))
        con.commit()
        self._responde(200)

    def _tchau(self, con, c):
        if self._dono_valido(c.get("sessao")):
            con.execute("UPDATE workers SET encerrado_em=now(), visto_em=now() WHERE id=%s", (c["sessao"],))
            con.commit()
        self._responde(200)

    def _reservar(self, con, c):
        sessao = c.get("sessao") or ""
        if not self._dono_valido(sessao):
            return self._responde(403, {"erro": "sessão de outro token"})
        host = sessao.rsplit(":", 1)[0]
        dono = f"{host}:{int(c.get('processo', 0))}"
        ed = pega_proxima(con, self.max_tentativas, dono, self.tempo_limite + 300)
        con.commit()
        if not ed:
            return self._responde(204)
        campos = ("id", "fonte", "url", "arquivo", "territory_id", "uf", "municipio", "esfera",
                  "data_publicacao", "edicao", "ind_extra", "sha256", "worker")
        self._responde(200, {"edicao": {k: ed[k] for k in campos}})

    def _ed(self, con, c) -> dict | None:
        if not self._dono_valido(c.get("dono")):
            self._responde(403, {"erro": "reserva de outro token"})
            return None
        ed = con.execute("SELECT * FROM edicoes WHERE id=%s", (int(c["id"]),)).fetchone()
        if not ed or ed["worker"] != c["dono"] or ed["status"] != "processando":
            self._responde(409, {"erro": "reserva perdida (venceu e outra máquina pegou a edição)"})
            return None
        return dict(ed, worker=c["dono"])

    def _renovar(self, con, c):
        if (ed := self._ed(con, c)) is None:
            return
        if c.get("download"):
            registra_download(con, ed, c["download"])
        con.execute("UPDATE edicoes SET lease_ate = now() + make_interval(secs => %s) WHERE id=%s",
                    (self.tempo_limite + 300, ed["id"]))
        con.commit()
        self._responde(200)

    def _concluir(self, con, c):
        if (ed := self._ed(con, c)) is None:
            return
        # os nomes de coluna viram SQL em grava(): só aceita colunas que existem na tabela
        if not isinstance(c.get("diario"), dict) or not set(c["diario"]) <= self.colunas_diario \
                or not isinstance(c.get("atos"), list):
            return self._responde(400, {"erro": "diário com campos desconhecidos"})
        try:
            grava(con, ed, c["diario"], c["atos"], self.versao)
            con.commit()
        except PerdeuReserva:
            con.rollback()
            return self._responde(409, {"erro": "reserva perdida"})
        self._responde(200, {"atos": len(c["atos"])})

    def _falhar(self, con, c):
        if (ed := self._ed(con, c)) is None:
            return
        con.execute("UPDATE edicoes SET status='erro', erro=%s, atualizado_em=now(), lease_ate=NULL WHERE id=%s",
                    (str(c.get("erro", ""))[:3000], ed["id"]))
        con.commit()
        self._responde(200)


def servir(host: str, porta: int, tempo_limite: int) -> None:
    db.cria_esquema()
    Coordenador.versao = versao_extrator()
    Coordenador.tempo_limite = tempo_limite
    with db.conecta() as c:
        Coordenador.colunas_diario = frozenset(r["column_name"] for r in c.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name='diarios'"))
    srv = ThreadingHTTPServer((host, porta), Coordenador)
    srv.daemon_threads = True
    print(f"coordenador em http://{host}:{porta} (versão do extrator {Coordenador.versao})", flush=True)

    def faxina():  # sessões remotas que sumiram sem dizer tchau
        while True:
            time.sleep(120)
            try:
                with db.conecta(autocommit=True) as c:
                    c.execute("UPDATE workers SET encerrado_em = visto_em WHERE encerrado_em IS NULL "
                              "AND visto_em < now() - interval '10 minutes'")
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=faxina, daemon=True).start()
    srv.serve_forever()


def tokens(acao: str, nome: str | None) -> None:
    db.cria_esquema()
    with db.conecta() as con:
        if acao == "criar":
            token = secrets.token_urlsafe(32)
            con.execute("""INSERT INTO tokens_api (nome, sha256) VALUES (%s, %s)
                           ON CONFLICT (nome) DO UPDATE SET sha256=EXCLUDED.sha256, criado_em=now(),
                           revogado_em=NULL""", (nome, _hash(token)))
            con.commit()
            print(f"token de {nome} (guarde agora; o banco só tem o hash):\n{token}")
        elif acao == "revogar":
            n = con.execute("UPDATE tokens_api SET revogado_em=now() WHERE nome=%s", (nome,)).rowcount
            con.commit()
            print("revogado" if n else "não encontrado")
        else:
            for r in con.execute("SELECT nome, criado_em, usado_em, revogado_em FROM tokens_api ORDER BY nome"):
                print(r["nome"], "| criado", r["criado_em"], "| último uso", r["usado_em"],
                      "| REVOGADO" if r["revogado_em"] else "")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("servir")
    s.add_argument("--host", default="127.0.0.1",
                   help="127.0.0.1 = só pelo túnel (Cloudflare); 0.0.0.0 = também pela rede local, sem HTTPS")
    s.add_argument("--porta", type=int, default=8765)
    s.add_argument("--tempo-limite", type=int, default=900, help="segundos por diário (a reserva dura isso + 5 min)")
    t = sub.add_parser("token")
    t.add_argument("acao", choices=["criar", "listar", "revogar"])
    t.add_argument("nome", nargs="?")
    args = ap.parse_args()
    if args.cmd == "servir":
        servir(args.host, args.porta, args.tempo_limite)
    else:
        if args.acao != "listar" and not args.nome:
            ap.error("informe o nome da máquina")
        tokens(args.acao, args.nome)


if __name__ == "__main__":
    main()
