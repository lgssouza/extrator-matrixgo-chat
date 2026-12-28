#!/usr/bin/env python3
"""
Backup da telefonia (SmartTalk / Voice & Bots da Matrix): lista de ligações + gravações.

  python telefonia.py extrair --inicio 2026-10-01      # lista de ligações, dia a dia (retomável)
  python telefonia.py audios                           # baixa as gravações (.mp3)
  python telefonia.py importar                         # monta dados/ligacoes.db para o site
  python telefonia.py tudo --inicio 2026-10-01         # os três em sequência

.env:
  TEL_URL=https://17546.talk.matrixdobrasil.ai
  TEL_TOKEN=xxxx-xxxx-...        (Configurações do painel de telefonia)
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
DADOS = Path(os.environ.get("DADOS_DIR", BASE_DIR / "dados"))
TEL = DADOS / "telefonia"
DB = DADOS / "ligacoes.db"


def carregar_env():
    env = BASE_DIR / ".env"
    if env.exists():
        for linha in env.read_text(encoding="utf-8").splitlines():
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                os.environ.setdefault(k.strip(), v.split(" #", 1)[0].strip().strip('"').strip("'"))


def config():
    carregar_env()
    url = os.environ.get("TEL_URL", "").rstrip("/")
    token = os.environ.get("TEL_TOKEN", "").strip()
    if not url or not token:
        sys.exit("ERRO: defina TEL_URL e TEL_TOKEN no .env")
    if not url.startswith("http"):
        url = "https://" + url
    return {"url": url, "token": token}


def rastreabilidade(s, cfg, d1, d2, tentativas=5):
    q = json.dumps({"num_token": cfg["token"], "dat_inicial": d1, "dat_final": d2})
    espera = 5
    for n in range(1, tentativas + 1):
        try:
            r = s.get(f"{cfg['url']}/ws/rest/restRastreabilidade.php", params={"query": q}, timeout=(30, 300))
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            j = r.json()
            if str(j.get("resposta")) == "1":
                return j.get("retorno") or []
            msg = html.unescape(str(j.get("msg", "")))
            if "nenhuma" in msg.lower():
                return []
            if "token" in msg.lower() or "autoriz" in msg.lower():
                sys.exit(f"ERRO: a API de telefonia respondeu '{msg}'. Confira TEL_TOKEN.")
            raise requests.HTTPError(f"resposta inesperada: {str(j)[:200]}")
        except (requests.RequestException, ValueError) as e:
            if n == tentativas:
                raise
            print(f"   ! {e}; nova tentativa em {espera}s")
            time.sleep(espera)
            espera = min(espera * 2, 120)


def cmd_extrair(a):
    cfg = config()
    s = requests.Session()
    pasta = TEL / "raw"
    pasta.mkdir(parents=True, exist_ok=True)
    dia, fim = dt.date.fromisoformat(a.inicio), dt.date.fromisoformat(a.fim)
    total = 0
    while dia <= fim:
        d = dia.isoformat()
        dia += dt.timedelta(days=1)
        arq = pasta / f"{d}.json"
        hoje = d >= dt.date.today().isoformat()
        if arq.exists() and not a.refazer and not hoje:
            continue
        lst = rastreabilidade(s, cfg, d, d)
        tmp = arq.with_suffix(".tmp")
        tmp.write_text(json.dumps(lst, ensure_ascii=False), encoding="utf-8")
        tmp.replace(arq)
        total += len(lst)
        print(f"  {d}: {len(lst)} ligações")
        time.sleep(a.pausa)
    print(f"Lista de ligações concluída ({total} nesta execução).")


def arquivos_de_audio():
    nomes = set()
    for arq in sorted((TEL / "raw").glob("*.json")):
        for x in json.loads(arq.read_text(encoding="utf-8")):
            n = (x.get("nom_arquivo") or "").strip().lstrip("/")
            if n and ".." not in n:
                nomes.add(n)
    return sorted(nomes)


def cmd_audios(a):
    cfg = config()
    s = requests.Session()
    destino = TEL / "audios"
    nomes = arquivos_de_audio()
    pend = [n for n in nomes if not (destino / f"{n}.mp3").exists()]
    print(f"{len(nomes)} gravações listadas; {len(pend)} para baixar.")
    falhas = []
    for i, n in enumerate(pend, 1):
        alvo = destino / f"{n}.mp3"
        alvo.parent.mkdir(parents=True, exist_ok=True)
        url = f"{cfg['url']}/public/gravacoes/{n}.mp3"
        try:
            r = s.get(url, timeout=(30, 300), stream=True)
            if r.status_code != 200 or "audio" not in r.headers.get("Content-Type", ""):
                raise requests.HTTPError(f"HTTP {r.status_code} {r.headers.get('Content-Type', '')}")
            tmp = alvo.with_suffix(".part")
            with open(tmp, "wb") as f:
                for bloco in r.iter_content(65536):
                    f.write(bloco)
            tmp.replace(alvo)
        except Exception as e:
            falhas.append(f"{n}\t{str(e)[:120]}")
            print(f"  ! {n} -> {str(e)[:120]}")
        if i % 200 == 0:
            print(f"  {i}/{len(pend)}", flush=True)
        time.sleep(a.pausa)
    arq_f = TEL / "audios_falhas.txt"
    if falhas:
        arq_f.write_text("\n".join(falhas) + "\n", encoding="utf-8")
        print(f"{len(falhas)} gravações não baixadas (lista em {arq_f}). Rode de novo para tentar outra vez.")
    elif arq_f.exists():
        arq_f.unlink()
    print("Gravações concluídas.")


RE_ARQ = re.compile(r"^\d+\.\d+-(?P<agente>\d*)-(?P<tipo>[a-z]+)-(?P<numero>\d*)")


def iso(d):
    m = re.match(r"(\d{2})/(\d{2})/(\d{4}) (\d{2}:\d{2}:\d{2})", d or "")
    return f"{m[3]}-{m[2]}-{m[1]} {m[4]}" if m else (d or "")


def cmd_importar(a=None):
    tmp = DB.with_suffix(".db.novo")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript("""
    CREATE TABLE ligacoes(
      id INTEGER PRIMARY KEY, cod_cdr TEXT, data TEXT, data_fim TEXT, origem TEXT, destino TEXT,
      seg_chamada INTEGER, seg_falados INTEGER, agente TEXT, cod_agente TEXT, tipo TEXT,
      resultado TEXT, arquivo TEXT, tem_audio INTEGER, raw TEXT,
      UNIQUE(cod_cdr, arquivo, destino));
    CREATE INDEX ix_lig_data ON ligacoes(data);
    CREATE INDEX ix_lig_origem ON ligacoes(origem);
    CREATE INDEX ix_lig_destino ON ligacoes(destino);
    """)
    audios = TEL / "audios"
    n = 0
    for arq in sorted((TEL / "raw").glob("*.json")):
        for x in json.loads(arq.read_text(encoding="utf-8")):
            nome = (x.get("nom_arquivo") or "").strip().lstrip("/")
            base = nome.rsplit("/", 1)[-1]
            m = RE_ARQ.match(base)
            tipo = {"ativo": "Saída", "fila": "Entrada"}.get(m["tipo"], m["tipo"]) if m else ""
            cur = con.execute(
                "INSERT OR IGNORE INTO ligacoes(cod_cdr,data,data_fim,origem,destino,seg_chamada,seg_falados,"
                "agente,cod_agente,tipo,resultado,arquivo,tem_audio,raw) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (x.get("cod_cdr", ""), iso(x.get("dat_ligacao")), iso(x.get("dat_termino")),
                 x.get("num_origem", ""), x.get("num_destino", ""),
                 int(x.get("num_seg_chamada") or 0), int(x.get("num_seg_bilhetado") or 0),
                 html.unescape(x.get("nom_agente") or ""), m["agente"] if m else "", tipo,
                 html.unescape(x.get("nom_resposta") or ""), nome,
                 1 if nome and (audios / f"{nome}.mp3").exists() else 0,
                 json.dumps(x, ensure_ascii=False)))
            n += cur.rowcount
        con.commit()
    tot, com, h = con.execute("SELECT count(*), sum(tem_audio), round(sum(seg_falados)/3600.0,1) FROM ligacoes").fetchone()
    per = con.execute("SELECT min(data), max(data) FROM ligacoes").fetchone()
    con.close()
    tmp.replace(DB)
    print(f"Banco de ligações gerado: {tot} ligações ({com or 0} com gravação, {h or 0} h faladas), "
          f"período {per[0]} a {per[1]}")


def main():
    p = argparse.ArgumentParser(description="Backup da telefonia Matrix (SmartTalk)")
    sub = p.add_subparsers(dest="cmd", required=True)
    hoje = dt.date.today().isoformat()
    e = sub.add_parser("extrair"); e.add_argument("--inicio", required=True); e.add_argument("--fim", default=hoje)
    e.add_argument("--pausa", type=float, default=1.0); e.add_argument("--refazer", action="store_true"); e.set_defaults(f=cmd_extrair)
    au = sub.add_parser("audios"); au.add_argument("--pausa", type=float, default=0.2); au.set_defaults(f=cmd_audios)
    im = sub.add_parser("importar"); im.set_defaults(f=cmd_importar)
    t = sub.add_parser("tudo"); t.add_argument("--inicio", required=True); t.add_argument("--fim", default=hoje)
    t.add_argument("--pausa", type=float, default=1.0); t.add_argument("--refazer", action="store_true")
    t.set_defaults(f=lambda a: (cmd_extrair(a), cmd_audios(argparse.Namespace(pausa=0.2)), cmd_importar()))
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
