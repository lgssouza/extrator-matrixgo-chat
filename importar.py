#!/usr/bin/env python3
"""
Lê os JSON brutos baixados pelo extrator (dados/raw/**.json) e monta o banco SQLite
pesquisável (dados/atendimentos.db), com busca full-text nas mensagens.

A resposta da /exportMulti não tem formato documentado pela Matrix, então o
normalizador reconhece vários nomes de campo possíveis (os usados nos outros
endpoints e no webhook da própria Matrix). O registro original sempre fica
guardado na coluna `raw`, então nada se perde mesmo se algum campo não for mapeado.

Uso:  python importar.py            (recria o banco do zero a partir dos arquivos)
"""
import json
import posixpath
import re
from urllib.parse import unquote, urlparse
import os
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DADOS = Path(os.environ.get("DADOS_DIR", BASE_DIR / "dados"))
DB = DADOS / "atendimentos.db"

# ---------- nomes de campo conhecidos ----------
K_ID = ["cod_atendimento", "id_atendimento", "codigo_atendimento", "codigo", "idatendimento", "atendimento_id", "id"]
K_PROTO = ["protocolo", "numero_protocolo", "num_protocolo", "nr_protocolo"]
K_INI = ["data_entrada", "dat_entrada", "data_atendimento", "dat_atendimento", "data_inicio", "dat_inicio", "data_criacao", "data"]
K_FIM = ["data_finalizacao", "dat_finalizacao", "data_termino", "data_fim", "dat_fim", "dat_termino"]
K_STATUS = ["ds_status", "status", "des_status", "nom_status", "status_atendimento"]
K_SERV = ["servico", "nom_servico", "des_servico"]
K_CANAL = ["canal", "tipo_integracao", "nom_canal", "des_canal", "integracao"]
K_CLASS = ["classificacao", "des_classificacao", "descricao_caminho_completo"]
K_AGENTE = ["agente", "nom_agente", "atendente", "nome_agente", "nom_atendente"]
K_CONTATO = ["nome", "contato", "nom_contato", "nome_contato", "cliente", "nom_cliente"]
K_FONE = ["telefone", "num_telefone", "celular", "fone", "whatsapp", "numero"]
K_CPF = ["cpf", "num_cpf", "cpf_cnpj", "cpf_informado"]
K_EMAIL = ["email", "nom_email", "des_email"]
K_TAGS = ["tags", "tag", "tags_atendimento", "des_tags"]
K_MSGS = ["mensagens", "messages", "msgs", "historico", "conversa", "chat"]

M_TEXTO = ["mensagem", "descricao_msg", "des_mensagem", "texto", "msg", "conteudo", "body", "text", "message"]
M_DATA = ["data_mensagem", "data_msg", "dat_mensagem", "dat_msg", "data_envio", "data", "timestamp", "dat_cadastro"]
M_AUTOR = ["autor", "nom_autor", "remetente", "origem", "from"]
M_ENTRANTE = ["boleano_entrante", "bol_entrante", "entrante", "is_entrante", "incoming"]
M_TIPO = ["tipo", "tip_msg", "tipo_mensagem", "tip_mensagem", "type"]
M_ANEXOS = ["anexos", "anexo", "arquivo", "arquivos", "url", "url_arquivo", "des_url", "midia", "media", "attachments"]
M_EXTRA = ["transcricao", "resumo", "assunto"]

TIPOS_MSG = {"1": "texto", "2": "imagem", "3": "vídeo", "4": "áudio", "5": "localização", "6": "arquivo",
             "8": "contato", "9": "link", "10": "HSM", "11": "pedido"}


STATUS_COD = {"1": "Aguardando atendimento", "2": "Em atendimento", "3": "Finalizado", "4": "Desconexão em fila",
              "5": "Cancelado", "6": "Transferido", "7": "Automático", "8": "Abandonado",
              "9": "Finalizado por inatividade", "10": "Abandono - redirecionado", "11": "Atendimento pendente",
              "12": "Finalizado por desconexão", "13": "Em pesquisa", "14": "Transferido pendência",
              "15": "Transferido para automático"}


def pega(d, chaves, aceitar_dict=False):
    if not isinstance(d, dict):
        return None
    low = {str(k).lower(): v for k, v in d.items()}
    for k in chaves:
        v = low.get(k)
        if v is None or v == "" or v == []:
            continue
        if isinstance(v, dict) and not aceitar_dict:
            continue
        if isinstance(v, list) and not aceitar_dict:
            continue
        return v
    return None


def texto(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v).strip()


def nome_de(v):
    if isinstance(v, dict):
        return texto(pega(v, ["nome", "nom_agente", "contato", "nom_contato", "login", "name"]))
    return texto(v)


def listas_de_registros(obj):
    """Encontra a lista de registros dentro da resposta, qualquer que seja o envelope."""
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            return obj
        return [x for x in obj if isinstance(x, dict)]
    if isinstance(obj, dict):
        if any(k in obj for k in ("atendimento", "mensagens")) or pega(obj, K_ID) is not None:
            return [obj]
        for k in ("rows", "data", "dados", "result", "results", "atendimentos", "items", "registros", "records"):
            v = obj.get(k)
            if isinstance(v, (list, dict)) and v:
                r = listas_de_registros(v)
                if r:
                    return r
        # dict indexado por id: {"123": {...}, "124": {...}}
        vals = list(obj.values())
        if vals and all(isinstance(v, dict) for v in vals):
            return vals
    return []


EMOJI_RE = re.compile(r"##([0-9a-fA-F]{4,6})##")
URL_SOLTA_RE = re.compile(r"^\s*(https?://\S+)\s*$", re.I)
NOME_ATENDENTE_RE = re.compile(r"^\*([^*\n]{2,80})\*\s*\n")
TIPOS_NOME = {"texto": "texto", "imagem": "imagem", "image": "imagem", "audio": "áudio", "áudio": "áudio",
              "video": "vídeo", "vídeo": "vídeo", "arquivo": "arquivo", "documento": "arquivo", "file": "arquivo"}
TIPOS_MIDIA = {"imagem", "vídeo", "áudio", "arquivo"}


def emojis(t):
    """A Matrix grava emojis como ##1f64f##; converte de volta para o caractere."""
    def troca(m):
        try:
            return chr(int(m.group(1), 16))
        except (ValueError, OverflowError):
            return m.group(0)
    return EMOJI_RE.sub(troca, t or "")


def limpar_url(u):
    """https://dominio/../public/x -> https://dominio/public/x"""
    p = urlparse(u)
    caminho = posixpath.normpath(p.path.replace("/../", "/")) if p.path else p.path
    return p._replace(path=caminho).geturl()


def eh_mensagem(m):
    """Descarta entradas que só carregam metadados (ex.: {"intent": ..., "cod_atendente": null})."""
    if not isinstance(m, dict):
        return bool(texto(m))
    return pega(m, M_TEXTO) is not None or pega(m, M_DATA) is not None or bool(pega(m, M_ANEXOS, aceitar_dict=True))


def lista_de_mensagens(v):
    if isinstance(v, dict):
        def chave(k):
            try:
                return (0, int(k))
            except (TypeError, ValueError):
                return (1, str(k))
        v = [v[k] for k in sorted(v, key=chave)]
    if isinstance(v, str):
        try:
            v = json.loads(v)
            return lista_de_mensagens(v)
        except ValueError:
            v = [v]
    return [m for m in (v or []) if eh_mensagem(m)]


def normalizar_msg(m, ordem):
    if not isinstance(m, dict):
        return {"ordem": ordem, "data": "", "autor": "", "entrante": None, "tipo": "", "texto": texto(m), "anexos": [], "raw": texto(m)}
    t = texto(pega(m, M_TEXTO))
    extras = [texto(m.get(k)) for k in M_EXTRA if texto(m.get(k))]
    anexos_raw = pega(m, M_ANEXOS, aceitar_dict=True)
    anexos = []
    if isinstance(anexos_raw, list):
        for x in anexos_raw:
            if isinstance(x, dict):
                u = pega(x, ["url", "link", "arquivo", "caminho", "path", "des_url", "src"])
                if u:
                    anexos.append({"url": texto(u), "nome": texto(pega(x, ["nome", "name", "nom_arquivo", "filename"]))})
            elif x:
                anexos.append({"url": texto(x), "nome": ""})
    elif isinstance(anexos_raw, dict):
        u = pega(anexos_raw, ["url", "link", "arquivo", "caminho", "path", "src"])
        if u:
            anexos.append({"url": texto(u), "nome": texto(pega(anexos_raw, ["nome", "name"]))})
    elif anexos_raw:
        anexos.append({"url": texto(anexos_raw), "nome": ""})

    tipo = texto(pega(m, M_TIPO))
    tipo = TIPOS_MSG.get(tipo, TIPOS_NOME.get(tipo.lower(), tipo))
    # anexo que vem como URL no próprio texto da mensagem (formato da Matrix)
    mu = URL_SOLTA_RE.match(t)
    if mu and (tipo in TIPOS_MIDIA or not anexos):
        u = mu.group(1)
        anexos.append({"url": u, "nome": unquote(Path(urlparse(limpar_url(u)).path).name)})
        t = ""
    for a in anexos:
        a.setdefault("tipo", tipo if tipo in TIPOS_MIDIA else "")
    t = emojis(t)

    autor = nome_de(pega(m, M_AUTOR, aceitar_dict=True))
    papel = autor
    mn = NOME_ATENDENTE_RE.match(t)
    if mn and (autor.lower() in ("atendente", "agente", "") or mn.group(1).strip().lower() == autor.lower()):
        autor = mn.group(1).strip()
        t = t[mn.end():]
    ent = pega(m, M_ENTRANTE)
    if ent is not None:
        ent = 1 if str(ent).lower() in ("1", "true", "s", "sim") else 0
    elif papel.lower() in ("cliente", "contato", "customer"):
        ent = 1
    elif papel:
        ent = 0
    full = t
    if extras:
        full = (t + "\n" if t else "") + "\n".join(extras)
    return {"ordem": ordem, "data": texto(pega(m, M_DATA)), "autor": autor, "entrante": ent,
            "tipo": tipo, "texto": full, "anexos": anexos, "raw": json.dumps(m, ensure_ascii=False)}


def normalizar(reg, origem):
    # junta sub-objetos comuns no mesmo nível (formato do webhook da Matrix)
    plano = dict(reg)
    at = reg.get("atendimento") if isinstance(reg.get("atendimento"), dict) else {}
    plano.update(at)
    cliente = reg.get("cliente") if isinstance(reg.get("cliente"), dict) else (
        reg.get("contato") if isinstance(reg.get("contato"), dict) else {})
    atendente = reg.get("atendente") if isinstance(reg.get("atendente"), dict) else (
        reg.get("agente") if isinstance(reg.get("agente"), dict) else {})

    msgs_raw = lista_de_mensagens(pega(reg, K_MSGS, aceitar_dict=True) or pega(at, K_MSGS, aceitar_dict=True) or [])

    tags = pega(plano, K_TAGS, aceitar_dict=True)
    if isinstance(tags, list):
        tags = ", ".join(nome_de(t) for t in tags)

    return {
        "id": texto(pega(at, K_ID) or pega(reg, K_ID)),
        "protocolo": texto(pega(plano, K_PROTO)),
        "data_inicio": texto(pega(plano, K_INI)),
        "data_fim": texto(pega(plano, K_FIM)),
        "status": STATUS_COD.get(texto(pega(plano, K_STATUS)), texto(pega(plano, K_STATUS))),
        "servico": texto(pega(plano, K_SERV)),
        "canal": texto(pega(plano, K_CANAL)),
        "classificacao": texto(pega(plano, K_CLASS)),
        "agente": nome_de(atendente) or nome_de(pega(plano, K_AGENTE)),
        "contato": nome_de(cliente) or nome_de(pega(plano, K_CONTATO)),
        "telefone": texto(pega(cliente, K_FONE) or pega(plano, K_FONE)),
        "cpf": texto(pega(cliente, K_CPF) or pega(plano, K_CPF)),
        "email": texto(pega(cliente, K_EMAIL) or pega(plano, K_EMAIL)),
        "tags": texto(tags),
        "origem": origem,
        "mensagens": [normalizar_msg(m, i) for i, m in enumerate(msgs_raw or [])],
        "raw": json.dumps({k: v for k, v in reg.items() if k not in K_MSGS}, ensure_ascii=False),
    }


def parece_linha_de_mensagem(reg):
    """Formato 'uma linha por mensagem' (sem lista de mensagens, mas com texto)."""
    return pega(reg, K_MSGS, aceitar_dict=True) is None and pega(reg, M_TEXTO) is not None


ESQUEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE atendimentos(
  id TEXT PRIMARY KEY, protocolo TEXT, data_inicio TEXT, data_fim TEXT, status TEXT,
  servico TEXT, canal TEXT, classificacao TEXT, agente TEXT, contato TEXT, telefone TEXT,
  cpf TEXT, email TEXT, tags TEXT, qtd_msgs INTEGER, origem TEXT, raw TEXT);
CREATE TABLE mensagens(
  id INTEGER PRIMARY KEY, atendimento_id TEXT, ordem INTEGER, data TEXT, autor TEXT,
  entrante INTEGER, tipo TEXT, texto TEXT, anexos TEXT, raw TEXT);
CREATE INDEX ix_msg_at ON mensagens(atendimento_id, ordem);
CREATE INDEX ix_at_data ON atendimentos(data_inicio);
CREATE INDEX ix_at_fone ON atendimentos(telefone);
CREATE INDEX ix_at_proto ON atendimentos(protocolo);
CREATE VIRTUAL TABLE mensagens_fts USING fts5(texto, content='mensagens', content_rowid='id',
  tokenize="unicode61 remove_diacritics 2");
CREATE VIRTUAL TABLE atendimentos_fts USING fts5(id UNINDEXED, protocolo, contato, telefone, cpf, email,
  agente, servico, tags, classificacao, tokenize="unicode61 remove_diacritics 2");
CREATE TABLE meta(chave TEXT PRIMARY KEY, valor TEXT);
"""


INSERT_AT = "INSERT INTO atendimentos VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
INSERT_MSG = ("INSERT INTO mensagens(atendimento_id,ordem,data,autor,entrante,tipo,texto,anexos,raw) "
              "VALUES(?,?,?,?,?,?,?,?,?)")
CAMPOS = ["protocolo", "data_inicio", "data_fim", "status", "servico", "canal", "classificacao",
          "agente", "contato", "telefone", "cpf", "email", "tags"]


def gravar(con, n):
    """Grava um atendimento já normalizado. Se o código já existe (mesmo atendimento vindo em
    outro arquivo), completa os campos vazios e fica com a versão que tem mais mensagens."""
    msgs = n["mensagens"]
    if not n["data_inicio"] and msgs:
        n["data_inicio"] = msgs[0]["data"]
    n["telefone"] = so_digitos_ou(n["telefone"])
    atual = con.execute("SELECT qtd_msgs FROM atendimentos WHERE id=?", (n["id"],)).fetchone()
    if atual is None:
        con.execute(INSERT_AT, (n["id"], *[n[c] for c in CAMPOS], len(msgs), n["origem"], n["raw"]))
        trocar_msgs = True
    else:
        sets = ", ".join(f"{c}=COALESCE(NULLIF({c},''), ?)" for c in CAMPOS)
        con.execute(f"UPDATE atendimentos SET {sets} WHERE id=?", (*[n[c] for c in CAMPOS], n["id"]))
        trocar_msgs = len(msgs) > (atual[0] or 0)
        if trocar_msgs:
            con.execute("DELETE FROM mensagens WHERE atendimento_id=?", (n["id"],))
            con.execute("UPDATE atendimentos SET qtd_msgs=?, raw=?, origem=? WHERE id=?",
                        (len(msgs), n["raw"], n["origem"], n["id"]))
    if trocar_msgs:
        con.executemany(INSERT_MSG, [(n["id"], m["ordem"], m["data"], m["autor"], m["entrante"], m["tipo"],
                                      m["texto"], json.dumps(m["anexos"], ensure_ascii=False), "")
                                     for m in msgs])


def importar():
    raw_dir = DADOS / "raw"
    arquivos = sorted(raw_dir.rglob("*.json")) if raw_dir.exists() else []
    if not arquivos:
        sys.exit(f"Nenhum arquivo em {raw_dir}. Rode o extrator primeiro.")
    tmp = DB.with_suffix(".db.novo")
    for suf in ("", "-wal", "-shm"):
        p = Path(str(tmp) + suf)
        if p.exists():
            p.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(ESQUEMA)
    con.execute("PRAGMA synchronous=OFF")
    con.execute("PRAGMA cache_size=-65536")  # ~64 MB

    sem_id = 0
    ignorados = 0
    fragmentos = 0
    # processa um arquivo (um dia) por vez: a memória usada não cresce com o tamanho do histórico
    for i, arq in enumerate(arquivos, 1):
        origem = f"{arq.parent.name}/{arq.name}"
        try:
            obj = json.loads(arq.read_text(encoding="utf-8"))
        except ValueError:
            print(f"  ! JSON inválido: {arq}")
            continue
        registros = listas_de_registros(obj)
        if not registros and obj not in ([], {}, None):
            ignorados += 1
        linhas_msg = {}
        for reg in registros:
            if parece_linha_de_mensagem(reg):
                rid = texto(pega(reg, K_ID)) or f"sem-id-{arq.stem}"
                linhas_msg.setdefault(rid, []).append(reg)
                continue
            n = normalizar(reg, origem)
            if not n["id"] and not n["protocolo"] and not n["mensagens"] and not n["contato"] and not n["telefone"]:
                # fragmento que a API devolve só com a intenção do bot ({"mensagens": {"15": {"intent": ...}}})
                fragmentos += 1
                continue
            if not n["id"]:
                sem_id += 1
                n["id"] = n["protocolo"] or f"sem-id-{arq.stem}-{sem_id}"
            gravar(con, n)
        for rid, linhas in linhas_msg.items():
            base = normalizar(linhas[0], origem)
            base["id"] = rid
            base["mensagens"] = [normalizar_msg(l, k) for k, l in enumerate(linhas)]
            gravar(con, base)
        del obj, registros, linhas_msg
        con.commit()
        if i % 100 == 0 or i == len(arquivos):
            print(f"  {i}/{len(arquivos)} arquivos importados ({arq.stem})", flush=True)

    print("  montando índices de busca...", flush=True)
    con.execute("INSERT INTO atendimentos_fts SELECT id, protocolo, contato, telefone, cpf, email, "
                "agente, servico, tags, classificacao FROM atendimentos")
    con.execute("INSERT INTO mensagens_fts(mensagens_fts) VALUES('rebuild')")
    import datetime
    con.execute("INSERT INTO meta VALUES('importado_em', ?)", (datetime.datetime.now().isoformat(timespec="seconds"),))
    con.commit()
    tot_at = con.execute("SELECT count(*) FROM atendimentos").fetchone()[0]
    tot_msg = con.execute("SELECT count(*) FROM mensagens").fetchone()[0]
    periodo = con.execute("SELECT min(data_inicio), max(data_inicio) FROM atendimentos").fetchone()
    sem_msg = con.execute("SELECT count(*) FROM atendimentos WHERE qtd_msgs=0").fetchone()[0]
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()
    tmp.replace(DB)
    for suf in ("-wal", "-shm"):
        p = Path(str(DB) + suf)
        if p.exists():
            p.unlink()
    print(f"Banco gerado: {DB}")
    print(f"  {tot_at} atendimentos, {tot_msg} mensagens, período {periodo[0]} a {periodo[1]}")
    if fragmentos:
        print(f"  {fragmentos} fragmentos vazios da API ignorados (só traziam a intenção do bot, sem atendimento).")
    if sem_msg:
        print(f"  Obs.: {sem_msg} atendimentos sem mensagens de texto (ligações de voz e pernas de transferência são normais aqui).")
    if sem_id:
        print(f"  Atenção: {sem_id} registros sem código de atendimento identificável (usado protocolo/sequencial).")
    if ignorados:
        print(f"  Atenção: {ignorados} arquivos com conteúdo em formato não reconhecido — rode 'python extrator.py sondar' e revise.")


def so_digitos_ou(v):
    d = "".join(c for c in v if c.isdigit())
    return d or v


def mesclar(atend, n):  # (não usado mais; mantido por compatibilidade)
    atual = atend.get(n["id"])
    if not atual:
        atend[n["id"]] = n
        return
    for k, v in n.items():
        if k == "mensagens":
            if len(v) > len(atual["mensagens"]):
                atual["mensagens"] = v
        elif not atual.get(k) and v:
            atual[k] = v


if __name__ == "__main__":
    importar()
