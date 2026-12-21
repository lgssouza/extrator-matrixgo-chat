#!/usr/bin/env python3
"""
Extrator de atendimentos do Matrix OMINI (Chatbots & IA) via API pública /exportMulti.

Baixa os dados DIA A DIA e salva o JSON bruto de cada dia em ./dados/raw/<tipo>/AAAA-MM-DD.json.
É retomável: se cair no meio, rode de novo que ele pula os dias já baixados.

Uso:
  # 1) teste rápido de um dia (mostra a estrutura da resposta)
  python extrator.py sondar --data 2026-11-10

  # 2) extração completa
  python extrator.py extrair --inicio 2022-01-01 --fim 2026-12-18

  # 3) baixar as mídias (imagens, áudios, PDFs) referenciadas nas mensagens
  python extrator.py midias

Configuração (arquivo .env ou variáveis de ambiente):
  MATRIX_URL=https://suaempresa.matrixdobrasil.ai   (o mesmo domínio que você usa para acessar)
  MATRIX_TOKEN=xxxxxxxx                              (Sistema > Configurações > Integrações)
  MATRIX_CONTA=                                      (opcional: cod_conta; vazio = todas)
  MATRIX_API_VERSAO=v2                               (v2 ou v1)
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, unquote

import requests

BASE_DIR = Path(__file__).resolve().parent
DADOS = Path(os.environ.get("DADOS_DIR", BASE_DIR / "dados"))
TIPOS_VALIDOS = ["attendance_detail", "chat_base", "transactional_base", "survey", "hsm", "req"]


def carregar_env():
    env = BASE_DIR / ".env"
    if env.exists():
        for linha in env.read_text(encoding="utf-8").splitlines():
            linha = linha.strip()
            if linha and not linha.startswith("#") and "=" in linha:
                k, v = linha.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


MODOS_AUTH = ("token", "bearer", "jwt", "jwt_bearer")


def config(exigir_token=True):
    carregar_env()
    url = os.environ.get("MATRIX_URL", "").rstrip("/")
    token = os.environ.get("MATRIX_TOKEN", "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    bruto = os.environ.get("MATRIX_AUTH", "token")
    modo = bruto.split("#", 1)[0].strip().strip('"').strip("'").strip().lower() or "token"
    if modo not in MODOS_AUTH:
        sys.exit(f"ERRO: MATRIX_AUTH={bruto!r} no .env; use um destes valores: {', '.join(MODOS_AUTH)}")
    login = os.environ.get("MATRIX_LOGIN", "").strip()
    chave = os.environ.get("MATRIX_CHAVE", "").strip()
    if not url:
        sys.exit("ERRO: defina MATRIX_URL no arquivo .env (veja .env.exemplo)")
    if modo.startswith("jwt") and not (login and chave):
        sys.exit("ERRO: MATRIX_AUTH=jwt exige MATRIX_LOGIN e MATRIX_CHAVE no .env")
    if exigir_token and not modo.startswith("jwt") and not token:
        sys.exit("ERRO: defina MATRIX_TOKEN no arquivo .env (veja .env.exemplo)")
    if not url.startswith("http"):
        url = "https://" + url
    return {
        "url": url, "token": token, "modo": modo, "login": login, "chave": chave,
        "conta": os.environ.get("MATRIX_CONTA", "").strip(),
        "timeout": int((os.environ.get("MATRIX_TIMEOUT", "600").split("#", 1)[0].strip() or "600")),
        "versao": os.environ.get("MATRIX_API_VERSAO", "v2").split("#", 1)[0].strip().strip('"').strip("'") or "v2",
    }


def obter_jwt(cfg):
    """Autentica em /rest/v2/authuser (login + chave) e devolve o token temporário."""
    r = requests.post(f"{cfg['url']}/rest/v2/authuser", json={"login": cfg["login"], "chave": cfg["chave"]},
                      headers={"Accept": "application/json"}, timeout=60)
    try:
        d = r.json()
    except ValueError:
        sys.exit(f"ERRO no authuser (HTTP {r.status_code}): {r.text[:300]}")
    tok = (d.get("result") or {}).get("token") if isinstance(d, dict) else None
    if not tok:
        sys.exit(f"ERRO no authuser: {str(d)[:300]}")
    return tok


def valor_auth(cfg):
    if cfg["modo"] == "token":
        return cfg["token"]
    if cfg["modo"] == "bearer":
        return "Bearer " + cfg["token"]
    jwt = obter_jwt(cfg)
    return jwt if cfg["modo"] == "jwt" else "Bearer " + jwt


def sessao(cfg):
    s = requests.Session()
    s.headers.update({"Authorization": valor_auth(cfg), "Accept": "application/json"})
    return s


def chamar_export(s, cfg, dia_ini, dia_fim, tipo, tentativas=6, timeout=None):
    url = f"{cfg['url']}/rest/{cfg['versao']}/exportMulti"
    params = {"dat_inicio": dia_ini, "dat_fim": dia_fim, "tip_exportacao": tipo}
    if cfg["conta"]:
        params["cod_conta"] = cfg["conta"]
    espera = 5
    for n in range(1, tentativas + 1):
        try:
            r = s.get(url, params=params, timeout=(30, timeout or cfg["timeout"]))
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            if r.status_code in (401, 403):
                if cfg["modo"].startswith("jwt") and n < tentativas:
                    # token temporário expirou: autentica de novo
                    s.headers["Authorization"] = valor_auth(cfg)
                    continue
                sys.exit(f"ERRO de autorização (HTTP {r.status_code}).\n{r.text[:300]}\n"
                         "Rode 'python extrator.py diagnosticar' para testar as formas de autenticação.")
            r.raise_for_status()
            try:
                dados = r.json()
            except ValueError:
                # resposta não-JSON: guarda como texto para análise
                return {"_resposta_nao_json": r.text}
            if isinstance(dados, dict) and str(dados.get("cod_error", "")) not in ("", "0", "None"):
                msg = dados.get("msg", "")
                if "autoriza" in str(msg).lower():
                    sys.exit(f"ERRO: a API respondeu '{msg}'. Confira o token e se o usuário tem permissão.")
                if "nenhum" in str(msg).lower() or "nao encontrado" in str(msg).lower() or "não encontrado" in str(msg).lower():
                    return []
                raise requests.HTTPError(f"API retornou erro: {dados}")
            return dados
        except (requests.RequestException, requests.HTTPError) as e:
            if n == tentativas:
                raise
            print(f"   ! falha ({e}); tentando de novo em {espera}s ({n}/{tentativas})")
            time.sleep(espera)
            espera = min(espera * 2, 300)


def contar(dados):
    """Tenta contar quantos registros vieram, seja qual for o formato."""
    if isinstance(dados, list):
        return len(dados)
    if isinstance(dados, dict):
        for k in ("rows", "data", "dados", "result", "results", "atendimentos", "items", "registros"):
            v = dados.get(k)
            if isinstance(v, list):
                return len(v)
            if isinstance(v, dict):
                c = contar(v)
                if c:
                    return c
        vals = list(dados.values())
        if vals and all(isinstance(v, dict) for v in vals) and "atendimento" not in dados:
            return len(vals)  # formato da v1: {"0": {...}, "1": {...}}
        return 1 if dados else 0
    return 0


def descrever(obj, prefixo="", nivel=0, max_nivel=4):
    """Imprime a 'forma' do JSON (chaves e tipos), sem despejar o conteúdo."""
    pad = "  " * nivel
    if nivel > max_nivel:
        return
    if isinstance(obj, dict):
        for k, v in list(obj.items())[:40]:
            tipo = type(v).__name__
            amostra = ""
            if isinstance(v, (str, int, float)) and v != "":
                amostra = f" = {str(v)[:50]!r}"
            print(f"{pad}{k}: {tipo}{amostra}")
            if isinstance(v, (dict, list)):
                descrever(v, k, nivel + 1, max_nivel)
    elif isinstance(obj, list):
        print(f"{pad}[lista com {len(obj)} itens] primeiro item:")
        if obj:
            descrever(obj[0], prefixo, nivel + 1, max_nivel)


def cmd_sondar(a):
    cfg = config()
    s = sessao(cfg)
    print(f"Consultando {cfg['url']}/rest/{cfg['versao']}/exportMulti  dia={a.data}  tipo={a.tipo}")
    dados = chamar_export(s, cfg, a.data, a.data, a.tipo)
    print(f"\nRegistros aparentes: {contar(dados)}\n\nEstrutura da resposta:")
    descrever(dados)
    destino = DADOS / "sondagem.json"
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nResposta completa salva em {destino}")


def baixar_dia(s, cfg, pasta, d, tipo, timeout=None, aviso="será tentado de novo no fim"):
    """Baixa e grava um dia. Devolve o nº de registros, ou None se a Matrix não respondeu."""
    try:
        dados = chamar_export(s, cfg, d, d, tipo, timeout=timeout)
    except (requests.RequestException, requests.HTTPError) as e:
        print(f"  {d}: FALHOU ({str(e)[:140]}) -> {aviso}")
        return None
    arq = pasta / f"{d}.json"
    tmp = arq.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False), encoding="utf-8")
    tmp.replace(arq)  # grava de forma atômica
    n = contar(dados)
    print(f"  {d}: {n} registros")
    return n


def cmd_extrair(a):
    cfg = config()
    s = sessao(cfg)
    ini = dt.date.fromisoformat(a.inicio)
    fim = dt.date.fromisoformat(a.fim)
    total = 0
    falhas_arq = DADOS / "dias_com_falha.txt"
    falhas = []
    for tipo in a.tipo:
        pasta = DADOS / "raw" / tipo
        pasta.mkdir(parents=True, exist_ok=True)
        dia = ini
        print(f"\n== Tipo {tipo}: {ini} até {fim} ==")
        while dia <= fim:
            d = dia.isoformat()
            dia += dt.timedelta(days=1)
            if (pasta / f"{d}.json").exists() and not a.refazer:
                continue
            n = baixar_dia(s, cfg, pasta, d, tipo)
            if n is None:
                falhas.append((tipo, d))
            else:
                total += n
            time.sleep(a.pausa)

    # segunda chance para os dias que falharam, com o dobro de tempo de espera
    if falhas:
        print(f"\n== Tentando de novo {len(falhas)} dia(s) que falharam (espera de {cfg['timeout'] * 2}s) ==")
        time.sleep(60)
        s = sessao(cfg)
        restantes = []
        for tipo, d in falhas:
            n = baixar_dia(s, cfg, DADOS / "raw" / tipo, d, tipo, timeout=cfg["timeout"] * 2, aviso="falhou de novo")
            if n is None:
                restantes.append((tipo, d))
            else:
                total += n
            time.sleep(a.pausa)
        falhas = restantes

    # plano B: dias grandes demais para o exportMulti -> atendimento por atendimento
    if falhas:
        print(f"\n== Buscando {len(falhas)} dia(s) atendimento por atendimento ==")
        restantes = []
        for tipo, d in falhas:
            if tipo != "attendance_detail":
                restantes.append((tipo, d))
                continue
            try:
                total += baixar_dia_por_atendimento(s, cfg, DADOS / "raw" / tipo, d)
            except Exception as e:
                print(f"  {d}: FALHOU também por atendimento ({str(e)[:160]})")
                restantes.append((tipo, d))
        falhas = restantes

    if falhas:
        falhas_arq.write_text("\n".join(f"{t} {d}" for t, d in falhas) + "\n", encoding="utf-8")
        print(f"\nATENÇÃO: {len(falhas)} dia(s) não foram baixados (lista em {falhas_arq}):")
        for t, d in falhas:
            print(f"   {d}")
        print("Rode o mesmo comando de novo mais tarde: só esses dias serão tentados.")
    elif falhas_arq.exists():
        falhas_arq.unlink()
    print(f"\nConcluído. {total} registros baixados nesta execução. Arquivos em {DADOS / 'raw'}")
    print("Próximo passo: python extrator.py midias   e depois   python importar.py")


def get_json(s, url, params, cfg, tentativas=5):
    espera = 5
    for n in range(1, tentativas + 1):
        try:
            r = s.get(url, params=params, timeout=(30, 180))
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            if n == tentativas:
                raise
            print(f"     ! {e}; nova tentativa em {espera}s")
            time.sleep(espera)
            espera = min(espera * 2, 120)


def baixar_dia_por_atendimento(s, cfg, pasta, d):
    """Plano B para dias grandes demais para o exportMulti: lista os atendimentos do dia
    pelo relatório analítico (paginado) e busca cada um com as mensagens."""
    base = f"{cfg['url']}/rest/v1"
    ids, linhas, pagina = [], {}, 1
    while True:
        params = {"data_inicial": d, "data_final": d, "page": pagina, "limit": 100}
        if cfg["conta"]:
            params["id_conta"] = cfg["conta"]
        resp = get_json(s, f"{base}/relAtAnalitico", params, cfg)
        rows = resp.get("rows", []) if isinstance(resp, dict) else []
        for row in rows:
            aid = str(row.get("id_atendimento") or row.get("cod_atendimento") or "")
            if aid and aid not in linhas:
                ids.append(aid)
                linhas[aid] = row
        total_pag = int(resp.get("total") or 0) if isinstance(resp, dict) else 0
        if not rows or pagina >= total_pag:
            break
        pagina += 1
        time.sleep(0.5)
    print(f"  {d}: {len(ids)} atendimentos no relatório; buscando um por um...")
    registros = []
    for i, aid in enumerate(ids, 1):
        det = get_json(s, f"{base}/atendimento", {"codigo_atendimento": aid}, cfg)
        if isinstance(det, list):
            det = det[0] if det else {}
        if not isinstance(det, dict):
            det = {}
        reg = dict(linhas[aid])          # dados do relatório (agente, tempos, canal...)
        reg.update({k: v for k, v in det.items() if v not in (None, "", [])})
        reg["id_atendimento"] = aid
        reg["_fonte"] = "relAtAnalitico+atendimento"
        registros.append(reg)
        if i % 100 == 0:
            print(f"     {i}/{len(ids)}")
        time.sleep(0.3)
    arq = pasta / f"{d}.json"
    tmp = arq.with_suffix(".tmp")
    tmp.write_text(json.dumps(registros, ensure_ascii=False), encoding="utf-8")
    tmp.replace(arq)
    print(f"  {d}: {len(registros)} registros (por atendimento)")
    return len(registros)


def cmd_por_atendimento(a):
    cfg = config()
    s = sessao(cfg)
    falhas_arq = DADOS / "dias_com_falha.txt"
    dias = a.data or []
    if not dias and falhas_arq.exists():
        dias = [l.split()[-1] for l in falhas_arq.read_text(encoding="utf-8").split() if l.strip() and l[0].isdigit()]
    if not dias:
        sys.exit("Informe --data AAAA-MM-DD (ou rode depois de uma extração que deixou dias pendentes).")
    pasta = DADOS / "raw" / "attendance_detail"
    pasta.mkdir(parents=True, exist_ok=True)
    restantes = []
    for d in dias:
        try:
            baixar_dia_por_atendimento(s, cfg, pasta, d)
        except Exception as e:
            print(f"  {d}: FALHOU também por atendimento ({str(e)[:160]})")
            restantes.append(d)
    if restantes:
        falhas_arq.write_text("".join(f"attendance_detail {d}\n" for d in restantes), encoding="utf-8")
    elif falhas_arq.exists() and not a.data:
        falhas_arq.unlink()
    print("Pronto. Rode 'importar' para atualizar o banco.")


def cmd_diagnosticar(a):
    """Testa as combinações de versão da API e formato de autenticação e diz qual funciona."""
    cfg = config(exigir_token=False)
    print(f"Domínio: {cfg['url']}")
    # 1) redirecionamento apaga o cabeçalho Authorization
    try:
        r = requests.get(f"{cfg['url']}/rest/v2/exportMulti", allow_redirects=False, timeout=30)
        if r.status_code in (301, 302, 303, 307, 308):
            print(f"\n!! O domínio redireciona para: {r.headers.get('Location')}")
            print("   Redirecionamentos descartam o token. Coloque em MATRIX_URL o endereço final (só o domínio).")
    except requests.RequestException as e:
        sys.exit(f"Não consegui acessar {cfg['url']}: {e}")

    tentativas = []
    if cfg["token"]:
        tentativas += [("token", "token puro", cfg["token"]), ("bearer", "Bearer + token", "Bearer " + cfg["token"])]
    if cfg["login"] and cfg["chave"]:
        try:
            jwt = obter_jwt(cfg)
            print("authuser (login + chave): OK, token temporário obtido")
            tentativas += [("jwt", "token do authuser", jwt), ("jwt_bearer", "Bearer + token do authuser", "Bearer " + jwt)]
        except SystemExit as e:
            print(f"authuser (login + chave): falhou -> {e}")
    else:
        print("(MATRIX_LOGIN/MATRIX_CHAVE não preenchidos: pulando teste do authuser)")
    if not tentativas:
        sys.exit("Preencha MATRIX_TOKEN ou MATRIX_LOGIN + MATRIX_CHAVE no .env")

    params = {"dat_inicio": a.data, "dat_fim": a.data, "tip_exportacao": "attendance_detail"}
    if cfg["conta"]:
        params["cod_conta"] = cfg["conta"]
    ok = None
    print(f"\nTestando exportMulti em {a.data}:")
    for versao in ("v2", "v1"):
        for modo, desc, valor in tentativas:
            try:
                r = requests.get(f"{cfg['url']}/rest/{versao}/exportMulti", params=params, timeout=120,
                                 allow_redirects=False, headers={"Authorization": valor, "Accept": "application/json"})
                corpo = r.text[:120].replace("\n", " ")
            except requests.RequestException as e:
                print(f"  {versao} | {desc:28} -> erro de conexão: {e}")
                continue
            autorizado = r.status_code == 200 and "autoriza" not in corpo.lower()
            print(f"  {versao} | {desc:28} -> HTTP {r.status_code}  {'OK' if autorizado else ''}  {corpo}")
            if autorizado and not ok:
                ok = (versao, modo)
    if ok:
        print(f"\nFUNCIONOU. Coloque no .env:\n  MATRIX_API_VERSAO={ok[0]}\n  MATRIX_AUTH={ok[1]}")
        print("Depois rode o 'sondar' de novo.")
    else:
        print("\nNenhuma combinação foi aceita. Confira:")
        print(" - o token é o de Sistema > Configurações > Integrações, copiado inteiro e sem espaços;")
        print(" - MATRIX_URL é o mesmo domínio em que você acessa a plataforma;")
        print(" - se a API pedir cod_conta, preencha MATRIX_CONTA;")
        print(" - teste com MATRIX_LOGIN e MATRIX_CHAVE (usuário de integração) para o authuser.")


URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
EXT_MIDIA = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".pdf", ".ogg", ".oga", ".opus", ".mp3",
             ".m4a", ".wav", ".mp4", ".3gp", ".mov", ".doc", ".docx", ".xls", ".xlsx", ".csv",
             ".txt", ".zip", ".rar", ".vcf", ".webm", ".amr", ".aac")


def achar_urls_midia(obj, cfg_url):
    """Procura URLs de anexos em qualquer lugar do JSON."""
    achadas = set()

    def anda(o, chave=""):
        if isinstance(o, dict):
            for k, v in o.items():
                anda(v, k.lower())
        elif isinstance(o, list):
            for v in o:
                anda(v, chave)
        elif isinstance(o, str) and "http" in o:
            for u in URL_RE.findall(o):
                u = u.rstrip(".,);]")
                caminho = urlparse(u).path.lower()
                chave_midia = any(x in chave for x in ("anexo", "arquivo", "url", "midia", "media", "file", "imagem", "audio", "video", "documento"))
                if caminho.endswith(EXT_MIDIA) or chave_midia or (cfg_url and u.startswith(cfg_url)):
                    achadas.add(u)
    anda(obj)
    return achadas


def limpar_url(u):
    """https://dominio/../public/x -> https://dominio/public/x (a Matrix grava assim)."""
    import posixpath
    p = urlparse(u)
    return p._replace(path=posixpath.normpath(p.path.replace("/../", "/")) if p.path else p.path).geturl()


def nome_local(url):
    p = urlparse(url)
    base = unquote(Path(urlparse(limpar_url(url)).path).name) or "arquivo"
    base = re.sub(r"[^\w.\- ]", "_", base)[:80]
    h = hashlib.sha1(url.encode()).hexdigest()[:12]
    return f"{h}_{base}"


def cmd_midias(a):
    cfg = config()
    s = sessao(cfg)
    pasta = DADOS / "midias"
    pasta.mkdir(parents=True, exist_ok=True)
    indice_arq = DADOS / "midias_indice.json"
    indice = json.loads(indice_arq.read_text(encoding="utf-8")) if indice_arq.exists() else {}
    urls = set()
    for arq in sorted((DADOS / "raw").rglob("*.json")):
        urls |= achar_urls_midia(json.loads(arq.read_text(encoding="utf-8")), cfg["url"])
    pend = [u for u in sorted(urls) if u not in indice]
    print(f"{len(urls)} URLs de mídia encontradas; {len(pend)} pendentes.")
    falhas = 0
    lista_falhas = []
    for i, u in enumerate(pend, 1):
        nome = nome_local(u)
        try:
            # só manda o token se a mídia estiver no domínio da própria Matrix
            headers = None if u.startswith(cfg["url"]) else {"Authorization": None}
            r = s.get(limpar_url(u), timeout=120, stream=True, headers=headers)
            r.raise_for_status()
            with open(pasta / nome, "wb") as f:
                for bloco in r.iter_content(65536):
                    f.write(bloco)
            indice[u] = nome
        except Exception as e:
            falhas += 1
            cod = getattr(getattr(e, "response", None), "status_code", "") or type(e).__name__
            lista_falhas.append(f"{cod}\t{urlparse(u).netloc}\t{u}")
            print(f"  ! {u[:90]} -> {str(e)[:160]}")
        if i % 50 == 0:
            indice_arq.write_text(json.dumps(indice, ensure_ascii=False), encoding="utf-8")
            print(f"  {i}/{len(pend)}")
    indice_arq.write_text(json.dumps(indice, ensure_ascii=False), encoding="utf-8")
    falhas_arq = DADOS / "midias_falhas.txt"
    if lista_falhas:
        falhas_arq.write_text("\n".join(lista_falhas) + "\n", encoding="utf-8")
        from collections import Counter
        resumo = Counter((l.split("\t")[1], l.split("\t")[0]) for l in lista_falhas)
        print("Falhas por endereço e motivo:")
        for (host, cod), qtd in resumo.most_common(15):
            print(f"   {qtd:6}  {host}  ({cod})")
        print(f"Lista completa em {falhas_arq}")
    elif falhas_arq.exists():
        falhas_arq.unlink()
    print(f"Mídias concluídas. Baixadas: {len(indice)}  Falhas nesta rodada: {falhas} (rode de novo para tentar outra vez)")


def main():
    p = argparse.ArgumentParser(description="Backup dos atendimentos Matrix OMINI via API")
    sub = p.add_subparsers(dest="cmd", required=True)

    s1 = sub.add_parser("sondar", help="consulta 1 dia e mostra a estrutura da resposta")
    s1.add_argument("--data", required=True, help="AAAA-MM-DD")
    s1.add_argument("--tipo", default="attendance_detail", choices=TIPOS_VALIDOS)
    s1.set_defaults(f=cmd_sondar)

    s2 = sub.add_parser("extrair", help="baixa um período, dia a dia")
    s2.add_argument("--inicio", required=True, help="AAAA-MM-DD")
    s2.add_argument("--fim", default=dt.date.today().isoformat(), help="AAAA-MM-DD (padrão: hoje)")
    s2.add_argument("--tipo", nargs="+", default=["attendance_detail"], choices=TIPOS_VALIDOS,
                    help="um ou mais tipos (padrão: attendance_detail = atendimentos com mensagens e tags)")
    s2.add_argument("--pausa", type=float, default=1.0, help="segundos entre chamadas (padrão 1)")
    s2.add_argument("--refazer", action="store_true", help="baixa de novo dias já salvos")
    s2.set_defaults(f=cmd_extrair)

    s0 = sub.add_parser("diagnosticar", help="testa versões da API e formas de autenticação")
    s0.add_argument("--data", default=(dt.date.today() - dt.timedelta(days=3)).isoformat(), help="AAAA-MM-DD")
    s0.set_defaults(f=cmd_diagnosticar)

    s4 = sub.add_parser("por-atendimento", help="busca dias grandes atendimento por atendimento (plano B)")
    s4.add_argument("--data", nargs="+", help="AAAA-MM-DD (padrão: dias de dados/dias_com_falha.txt)")
    s4.set_defaults(f=cmd_por_atendimento)

    s3 = sub.add_parser("midias", help="baixa anexos (imagens, áudios, documentos) citados nas mensagens")
    s3.set_defaults(f=cmd_midias)

    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
