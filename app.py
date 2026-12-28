#!/usr/bin/env python3
"""
Sistema web de consulta ao histórico de atendimentos exportado da Matrix.

Rodar localmente:   python app.py           (abre em http://localhost:8000)
Em produção:        gunicorn -w 2 -b 0.0.0.0:8000 app:app   (ou docker compose up -d)

Variáveis (.env): APP_USUARIO, APP_SENHA, APP_SECRET
"""
import json
import os
import re
import secrets
import sqlite3
from functools import wraps
from pathlib import Path

from flask import (Flask, abort, g, redirect, render_template_string, request,
                   send_from_directory, session, url_for)
from markupsafe import Markup, escape

BASE_DIR = Path(__file__).resolve().parent
env = BASE_DIR / ".env"
if env.exists():
    for linha in env.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if linha and not linha.startswith("#") and "=" in linha:
            k, v = linha.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

DADOS = Path(os.environ.get("DADOS_DIR", BASE_DIR / "dados"))
DB = DADOS / "atendimentos.db"
MIDIAS = DADOS / "midias"
DB_LIG = DADOS / "ligacoes.db"
AUDIOS = DADOS / "telefonia" / "audios"
USUARIO = os.environ.get("APP_USUARIO", "admin")
SENHA = os.environ.get("APP_SENHA", "")
POR_PAGINA = 50

app = Flask(__name__)
def _chave_sessao():
    """Usa APP_SECRET; se vazio, gera uma vez e guarda em dados/.app_secret (igual para todos os workers)."""
    v = os.environ.get("APP_SECRET", "").strip()
    if v and not v.startswith("troque"):
        return v
    arq = DADOS / ".app_secret"
    try:
        DADOS.mkdir(parents=True, exist_ok=True)
        fd = os.open(arq, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    return arq.read_text().strip()


app.secret_key = _chave_sessao()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

_indice_midias = {"mtime": None, "dados": {}}


def indice_midias():
    arq = DADOS / "midias_indice.json"
    if not arq.exists():
        return {}
    mt = arq.stat().st_mtime
    if _indice_midias["mtime"] != mt:
        _indice_midias["dados"] = json.loads(arq.read_text(encoding="utf-8"))
        _indice_midias["mtime"] = mt
    return _indice_midias["dados"]


def db():
    if "db" not in g:
        if not DB.exists():
            abort(503, "Banco ainda não gerado. Rode: python importar.py")
        g.db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def fechar(_):
    d = g.pop("db", None)
    if d:
        d.close()


def login_obrigatorio(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("ok"):
            return redirect(url_for("login", next=request.path))
        return f(*a, **k)
    return w


@app.after_request
def cabecalhos(r):
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["X-Robots-Tag"] = "noindex, nofollow"
    return r


# ---------------- busca ----------------
def consulta_fts(q):
    """Converte o texto digitado numa consulta FTS5 segura.
    "frase exata" entre aspas é respeitada; demais palavras viram prefixo (cancel -> cancelamento)."""
    partes = []
    for frase, palavra in re.findall(r'"([^"]+)"|(\S+)', q):
        if frase:
            partes.append('"' + frase.replace('"', "") + '"')
        else:
            w = re.sub(r"[^\w@.\-]", "", palavra)
            if w:
                partes.append('"' + w.replace('"', "") + '"*')
    return " ".join(partes)


def buscar(params):
    q = params.get("q", "").strip()
    campo = params.get("campo", "").strip()
    de, ate = params.get("de", "").strip(), params.get("ate", "").strip()
    agente = params.get("agente", "").strip()
    status = params.get("status", "").strip()
    pagina = max(int(params.get("p", 1) or 1), 1)

    where, args = [], []
    juntar_fts = ""
    snippet = "NULL"
    if q:
        fq = consulta_fts(q)
        if fq:
            juntar_fts = """JOIN (SELECT m.atendimento_id aid, min(f.rowid) mid
                              FROM mensagens_fts f JOIN mensagens m ON m.id=f.rowid
                              WHERE mensagens_fts MATCH ? GROUP BY m.atendimento_id) hit ON hit.aid=a.id"""
            args.append(fq)
            snippet = "(SELECT texto FROM mensagens WHERE id=hit.mid)"
    if campo:
        digitos = re.sub(r"\D", "", campo)
        conds = ["a.protocolo = ?", "a.id = ?", "a.contato LIKE ?", "a.email LIKE ?"]
        cargs = [campo, campo, f"%{campo}%", f"%{campo}%"]
        if len(digitos) >= 4:
            conds += ["a.telefone LIKE ?", "a.cpf LIKE ?", "a.protocolo LIKE ?"]
            cargs += [f"%{digitos}%", f"%{digitos}%", f"%{digitos}%"]
        where.append("(" + " OR ".join(conds) + ")")
        args += cargs
    if de:
        where.append("a.data_inicio >= ?"); args.append(de)
    if ate:
        where.append("a.data_inicio <= ?"); args.append(ate + " 23:59:59")
    if agente:
        where.append("a.agente = ?"); args.append(agente)
    if status:
        where.append("a.status = ?"); args.append(status)
    w = ("WHERE " + " AND ".join(where)) if where else ""
    base = f"FROM atendimentos a {juntar_fts} {w}"
    total = db().execute(f"SELECT count(*) {base}", args).fetchone()[0]
    rows = db().execute(
        f"""SELECT a.id, a.protocolo, a.data_inicio, a.contato, a.telefone, a.agente, a.status,
                   a.servico, a.canal, a.qtd_msgs, {snippet} AS trecho
            {base} ORDER BY a.data_inicio DESC LIMIT ? OFFSET ?""",
        args + [POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
    return rows, total, pagina


ACENTOS = {"a": "aáàâãä", "e": "eéèêë", "i": "iíìîï", "o": "oóòôõö", "u": "uúùûü", "c": "cç", "n": "nñ"}


def padrao_sem_acento(termo):
    import unicodedata
    base = "".join(ch for ch in unicodedata.normalize("NFD", termo.lower()) if unicodedata.category(ch) != "Mn")
    return "".join(f"[{ACENTOS[ch]}]" if ch in ACENTOS else re.escape(ch) for ch in base)


def destacar(t, q, limite=None):
    t = t or ""
    if limite and len(t) > limite:
        # recorta em volta do primeiro termo encontrado
        termos = [x for x in re.findall(r"\w+", q or "") if len(x) > 1]
        pos = 0
        for termo in termos:
            i = t.lower().find(termo.lower())
            if i >= 0:
                pos = i
                break
        ini = max(pos - limite // 3, 0)
        t = ("…" if ini else "") + t[ini:ini + limite] + ("…" if ini + limite < len(t) else "")
    s = str(escape(t))
    for termo in sorted({x for x in re.findall(r"\w+", q or "") if len(x) > 1}, key=len, reverse=True):
        s = re.sub(rf"(?i)(?<![\w&])({padrao_sem_acento(termo)}\w*)", r"<mark>\1</mark>", s)
    return Markup(s.replace("\n", "<br>"))


app.jinja_env.filters["destacar"] = destacar


def fmt_data(v):
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[ T]?(\d{2}:\d{2})?", v or "")
    if not m:
        return v or ""
    return f"{m[3]}/{m[2]}/{m[1]}" + (f" {m[4]}" if m[4] else "")


def fmt_fone(v):
    d = re.sub(r"\D", "", v or "")
    if d.startswith("55") and len(d) in (12, 13):
        d = d[2:]
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    return v or ""


app.jinja_env.filters["data"] = fmt_data
app.jinja_env.filters["fone"] = fmt_fone


# ---------------- rotas ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    erro = None
    if request.method == "POST":
        if not SENHA:
            erro = "Defina APP_SENHA no arquivo .env antes de usar o sistema."
        elif secrets.compare_digest(request.form.get("u", ""), USUARIO) and \
                secrets.compare_digest(request.form.get("s", ""), SENHA):
            session.clear()
            session["ok"] = True
            session.permanent = True
            nxt = request.args.get("next", "/")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        else:
            erro = "Usuário ou senha inválidos."
    return render_template_string(TPL_BASE, conteudo=render_template_string(TPL_LOGIN, erro=erro), titulo="Entrar", logado=False)


@app.route("/sair")
def sair():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_obrigatorio
def inicio():
    c = db()
    stats = c.execute("SELECT count(*) n, min(data_inicio) ini, max(data_inicio) fim FROM atendimentos").fetchone()
    nmsg = c.execute("SELECT count(*) FROM mensagens").fetchone()[0]
    agentes = [r[0] for r in c.execute("SELECT DISTINCT agente FROM atendimentos WHERE agente<>'' ORDER BY 1")]
    status = [r[0] for r in c.execute("SELECT DISTINCT status FROM atendimentos WHERE status<>'' ORDER BY 1")]
    filtrou = any(request.args.get(k) for k in ("q", "campo", "de", "ate", "agente", "status"))
    rows, total, pagina = buscar(request.args) if filtrou else ([], 0, 1)
    args_sem_p = {k: v for k, v in request.args.items() if k != "p"}
    html = render_template_string(TPL_BUSCA, stats=stats, nmsg=nmsg, agentes=agentes, lista_status=status,
                                  a=request.args, rows=rows, total=total, pagina=pagina, filtrou=filtrou,
                                  paginas=(total + POR_PAGINA - 1) // POR_PAGINA, args_sem_p=args_sem_p)
    return render_template_string(TPL_BASE, conteudo=html, titulo="Busca", logado=True)


@app.route("/atendimento/<path:aid>")
@login_obrigatorio
def atendimento(aid):
    c = db()
    a = c.execute("SELECT * FROM atendimentos WHERE id=?", (aid,)).fetchone()
    if not a:
        abort(404)
    msgs = []
    idx = indice_midias()
    for m in c.execute("SELECT * FROM mensagens WHERE atendimento_id=? ORDER BY ordem", (aid,)):
        anexos = []
        for x in json.loads(m["anexos"] or "[]"):
            u = x.get("url", "")
            local = idx.get(u)
            nome = x.get("nome") or (u.rsplit("/", 1)[-1] if u else "anexo")
            ext = nome.rsplit(".", 1)[-1].lower() if "." in nome else ""
            tp = x.get("tipo", "")
            anexos.append({"href": url_for("midia", nome=local) if local else u, "nome": nome, "local": bool(local),
                           "img": tp == "imagem" or ext in ("jpg", "jpeg", "png", "gif", "webp"),
                           "audio": tp == "áudio" or ext in ("ogg", "oga", "opus", "mp3", "m4a", "wav", "aac", "amr"),
                           "video": tp == "vídeo" or ext in ("mp4", "3gp", "mov", "webm")})
        msgs.append({**dict(m), "anexos_l": anexos})
    outros = []
    if a["telefone"]:
        outros = c.execute("SELECT id, data_inicio, protocolo, status FROM atendimentos WHERE telefone=? AND id<>? ORDER BY data_inicio DESC LIMIT 30",
                           (a["telefone"], aid)).fetchall()
    raw = json.dumps(json.loads(a["raw"]), ensure_ascii=False, indent=2)
    html = render_template_string(TPL_ATEND, a=a, msgs=msgs, q=request.args.get("q", ""), outros=outros, raw=raw)
    return render_template_string(TPL_BASE, conteudo=html, titulo=f"Atendimento {a['protocolo'] or a['id']}", logado=True)


def db_lig():
    if "db_lig" not in g:
        if not DB_LIG.exists():
            return None
        g.db_lig = sqlite3.connect(f"file:{DB_LIG}?mode=ro", uri=True)
        g.db_lig.row_factory = sqlite3.Row
    return g.db_lig


@app.teardown_appcontext
def fechar_lig(_):
    d = g.pop("db_lig", None)
    if d:
        d.close()


def fmt_dur(seg):
    seg = int(seg or 0)
    return f"{seg // 3600}:{seg % 3600 // 60:02d}:{seg % 60:02d}" if seg >= 3600 else f"{seg // 60}:{seg % 60:02d}"


app.jinja_env.filters["dur"] = fmt_dur


@app.route("/ligacoes")
@login_obrigatorio
def ligacoes():
    c = db_lig()
    if c is None:
        html = '<div class="card">Banco de ligações ainda não gerado. Rode: <code>python telefonia.py tudo --inicio 2026-10-01</code></div>'
        return render_template_string(TPL_BASE, conteudo=html, titulo="Ligações", logado=True)
    a = request.args
    where, args = [], []
    num = re.sub(r"\D", "", a.get("numero", ""))
    if num:
        chave = num[-8:]  # ignora 55/DDD/9º dígito na comparação
        where.append("(origem LIKE ? OR destino LIKE ?)"); args += [f"%{chave}%", f"%{chave}%"]
    for campo, col in (("tipo", "tipo"), ("resultado", "resultado"), ("ramal", "origem")):
        if a.get(campo):
            where.append(f"{col} = ?"); args.append(a.get(campo))
    if a.get("de"):
        where.append("data >= ?"); args.append(a.get("de"))
    if a.get("ate"):
        where.append("data <= ?"); args.append(a.get("ate") + " 23:59:59")
    if a.get("audio") == "1":
        where.append("seg_falados > 0 AND tem_audio = 1")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    pagina = max(int(a.get("p", 1) or 1), 1)
    total = c.execute(f"SELECT count(*) FROM ligacoes {w}", args).fetchone()[0]
    rows = c.execute(f"SELECT * FROM ligacoes {w} ORDER BY data DESC LIMIT ? OFFSET ?",
                     args + [POR_PAGINA, (pagina - 1) * POR_PAGINA]).fetchall()
    stats = c.execute("SELECT count(*) n, min(data) ini, max(data) fim, sum(seg_falados) seg FROM ligacoes").fetchone()
    resultados = [r[0] for r in c.execute("SELECT DISTINCT resultado FROM ligacoes WHERE resultado<>'' ORDER BY 1")]
    tipos = [r[0] for r in c.execute("SELECT DISTINCT tipo FROM ligacoes WHERE tipo<>'' ORDER BY 1")]
    args_sem_p = {k: v for k, v in a.items() if k != "p"}
    html = render_template_string(TPL_LIG, rows=rows, total=total, pagina=pagina, a=a, stats=stats,
                                  resultados=resultados, tipos=tipos, args_sem_p=args_sem_p,
                                  paginas=(total + POR_PAGINA - 1) // POR_PAGINA)
    return render_template_string(TPL_BASE, conteudo=html, titulo="Ligações", logado=True)


@app.route("/gravacao/<path:nome>")
@login_obrigatorio
def gravacao(nome):
    return send_from_directory(AUDIOS, nome, mimetype="audio/mpeg")


@app.route("/midia/<path:nome>")
@login_obrigatorio
def midia(nome):
    return send_from_directory(MIDIAS, nome)


@app.route("/saude")
def saude():
    return {"ok": DB.exists()}


# ---------------- templates ----------------
TPL_BASE = """<!doctype html><html lang="pt-br"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{{titulo}} · Histórico de Atendimentos</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--tx:#1d2430;--mut:#6b7380;--bd:#e2e5ea;--pri:#0f766e;--in:#fff;--out:#d9fdd3;--mk:#ffe58a}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--tx)}
header{background:#0b3b37;color:#fff;padding:12px 20px;display:flex;align-items:center;gap:16px}
header a{color:#cfeeea;text-decoration:none}header .t{font-weight:600;font-size:17px;color:#fff}header .sp{flex:1}
main{max-width:1150px;margin:0 auto;padding:20px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:16px;margin-bottom:16px}
input,select,button{font:inherit;padding:8px 10px;border:1px solid var(--bd);border-radius:7px;background:#fff}
button{background:var(--pri);color:#fff;border:0;cursor:pointer;padding:9px 18px}button.sec{background:#e8ebef;color:var(--tx)}
.grid{display:grid;grid-template-columns:2fr 1.4fr 1fr 1fr;gap:10px}.grid2{display:grid;grid-template-columns:1fr 1fr auto;gap:10px;margin-top:10px}
label{font-size:12px;color:var(--mut);display:block;margin-bottom:3px}.w{width:100%}
.mut{color:var(--mut)}.stats{display:flex;gap:28px;flex-wrap:wrap}.stats b{font-size:20px;display:block}
table{width:100%;border-collapse:collapse}td,th{padding:9px 8px;border-bottom:1px solid var(--bd);text-align:left;vertical-align:top}
th{font-size:12px;color:var(--mut);font-weight:600}tr.l:hover{background:#f7faf9;cursor:pointer}
.tr{font-size:13px;color:#3d4653;margin-top:3px}mark{background:var(--mk);padding:0 1px;border-radius:2px}
.pag a,.pag span{display:inline-block;padding:5px 10px;margin:2px;border-radius:6px;border:1px solid var(--bd);text-decoration:none;color:var(--tx);background:#fff}
.pag span{background:var(--pri);color:#fff;border-color:var(--pri)}
.chat{background:#efeae2;border-radius:10px;padding:16px;display:flex;flex-direction:column;gap:6px}
.b{max-width:75%;padding:7px 10px 4px;border-radius:9px;box-shadow:0 1px 1px #0001;white-space:normal;word-wrap:break-word}
.b.in{background:var(--in);align-self:flex-start}.b.out{background:var(--out);align-self:flex-end}.b.sys{background:#fff7d6;align-self:center;font-size:13px;max-width:90%}
.b .h{font-size:12px;color:var(--pri);font-weight:600}.b .d{font-size:11px;color:var(--mut);text-align:right;margin-top:2px}
.b img{max-width:280px;border-radius:6px;display:block;margin:4px 0}.ax{font-size:13px;display:block;margin:3px 0}
dl{display:grid;grid-template-columns:auto 1fr auto 1fr;gap:4px 14px;margin:0}dt{color:var(--mut);font-size:13px}dd{margin:0}
pre{background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px;overflow:auto;max-height:420px;font-size:12px}
.err{background:#fde8e8;color:#8a1c1c;padding:10px;border-radius:7px;margin-bottom:10px}
@media(max-width:760px){.grid,.grid2,dl{grid-template-columns:1fr}.b{max-width:92%}.hide-m{display:none}}
@media print{header,form,.noprint{display:none}main{padding:0}.card{border:0}}
</style></head><body>
<header><a class="t" href="/">Histórico de Atendimentos</a><span class="mut" style="color:#9fd6cf">backup WhatsApp e telefonia · Matrix</span><span class="sp"></span>{% if logado %}<a href="/">Conversas</a><a href="/ligacoes">Ligações</a><a href="/sair">Sair</a>{% endif %}</header>
<main>{{conteudo|safe}}</main></body></html>"""

TPL_LOGIN = """<div class="card" style="max-width:360px;margin:60px auto">
<h2 style="margin-top:0">Entrar</h2>{% if erro %}<div class="err">{{erro}}</div>{% endif %}
<form method="post"><label>Usuário</label><input class="w" name="u" autofocus autocomplete="username"><br><br>
<label>Senha</label><input class="w" type="password" name="s" autocomplete="current-password"><br><br>
<button class="w">Entrar</button></form></div>"""

TPL_BUSCA = """<div class="card stats"><div><b>{{'{:,}'.format(stats.n).replace(',','.')}}</b><span class="mut">atendimentos</span></div>
<div><b>{{'{:,}'.format(nmsg).replace(',','.')}}</b><span class="mut">mensagens</span></div>
<div><b>{{stats.ini|data}} → {{stats.fim|data}}</b><span class="mut">período</span></div></div>
<form class="card" method="get">
<div class="grid">
 <div><label>Buscar no texto das conversas</label><input class="w" name="q" value="{{a.q or ''}}" placeholder='ex.: cancelamento  ou  "segunda via"'></div>
 <div><label>Telefone, protocolo, nome, CPF ou e-mail</label><input class="w" name="campo" value="{{a.campo or ''}}" placeholder="ex.: 35999998888"></div>
 <div><label>De</label><input class="w" type="date" name="de" value="{{a.de or ''}}"></div>
 <div><label>Até</label><input class="w" type="date" name="ate" value="{{a.ate or ''}}"></div>
</div>
<div class="grid2">
 <div><label>Atendente</label><select class="w" name="agente"><option value="">Todos</option>{% for x in agentes %}<option {% if a.agente==x %}selected{% endif %}>{{x}}</option>{% endfor %}</select></div>
 <div><label>Status</label><select class="w" name="status"><option value="">Todos</option>{% for x in lista_status %}<option {% if a.status==x %}selected{% endif %}>{{x}}</option>{% endfor %}</select></div>
 <div style="align-self:end;display:flex;gap:8px"><button>Buscar</button><a href="/"><button type="button" class="sec">Limpar</button></a></div>
</div></form>
{% if filtrou %}<div class="card"><div class="mut" style="margin-bottom:8px">{{total}} atendimento(s) encontrado(s)</div>
{% if rows %}<table><tr><th>Data</th><th>Contato</th><th class="hide-m">Protocolo</th><th class="hide-m">Atendente</th><th class="hide-m">Status</th></tr>
{% for r in rows %}<tr class="l" onclick="location.href='/atendimento/{{r.id|urlencode}}?q={{(a.q or '')|urlencode}}'">
<td style="white-space:nowrap">{{r.data_inicio|data}}</td>
<td><b>{{r.contato or '—'}}</b> <span class="mut">{{r.telefone|fone}}</span>
{% if r.trecho %}<div class="tr">{{r.trecho|destacar(a.q, 220)}}</div>{% endif %}</td>
<td class="hide-m">{{r.protocolo}}</td><td class="hide-m">{{r.agente}}</td><td class="hide-m">{{r.status}}</td></tr>{% endfor %}</table>
{% if paginas>1 %}<div class="pag" style="margin-top:12px">{% for p in range(1, paginas+1) %}{% if p==pagina %}<span>{{p}}</span>{% elif p<=3 or p>paginas-2 or (p-pagina)|abs<3 %}<a href="?{{args_sem_p|urlencode}}&p={{p}}">{{p}}</a>{% elif p==4 or p==paginas-2 %}…{% endif %}{% endfor %}</div>{% endif %}
{% endif %}</div>{% endif %}"""

TPL_ATEND = """<p class="noprint"><a href="javascript:history.back()">← voltar</a> · <a href="javascript:print()">imprimir / salvar PDF</a></p>
<div class="card"><h2 style="margin:0 0 10px">{{a.contato or 'Contato sem nome'}} <span class="mut" style="font-weight:400">{{a.telefone|fone}}</span></h2>
<dl><dt>Protocolo</dt><dd>{{a.protocolo or '—'}}</dd><dt>Código</dt><dd>{{a.id}}</dd>
<dt>Início</dt><dd>{{a.data_inicio|data}}</dd><dt>Fim</dt><dd>{{a.data_fim|data or '—'}}</dd>
<dt>Atendente</dt><dd>{{a.agente or '—'}}</dd><dt>Status</dt><dd>{{a.status or '—'}}</dd>
<dt>Serviço</dt><dd>{{a.servico or '—'}}</dd><dt>Canal</dt><dd>{{a.canal or '—'}}</dd>
{% if a.cpf %}<dt>CPF/CNPJ</dt><dd>{{a.cpf}}</dd>{% endif %}{% if a.email %}<dt>E-mail</dt><dd>{{a.email}}</dd>{% endif %}
{% if a.tags %}<dt>Tags</dt><dd>{{a.tags}}</dd>{% endif %}{% if a.classificacao %}<dt>Classificação</dt><dd>{{a.classificacao}}</dd>{% endif %}</dl></div>
<div class="chat">{% for m in msgs %}
{% set cls = 'in' if m.entrante==1 else ('sys' if (m.autor or '')|lower in ['sistema','system','bot'] else 'out') %}
<div class="b {{cls}}"><div class="h">{{m.autor or ('Cliente' if m.entrante==1 else '')}}{% if m.tipo and m.tipo not in ['texto','TEXTO'] %} · <span class="mut">{{m.tipo}}</span>{% endif %}</div>
{% if m.texto %}<div>{{m.texto|destacar(q)}}</div>{% endif %}
{% for x in m.anexos_l %}{% if x.img %}<a href="{{x.href}}" target="_blank"><img src="{{x.href}}" alt="{{x.nome}}" loading="lazy"></a>
{% elif x.audio %}<audio controls preload="none" src="{{x.href}}"></audio>
{% elif x.video %}<video controls preload="none" src="{{x.href}}" style="max-width:300px;display:block"></video>{% endif %}
<a class="ax" href="{{x.href}}" target="_blank" rel="noopener">📎 {{x.nome}}{% if not x.local %} <span class="mut">(link original Matrix)</span>{% endif %}</a>{% endfor %}
<div class="d">{{m.data|data}}</div></div>{% else %}<p class="mut">Nenhuma mensagem neste registro.</p>{% endfor %}</div>
{% if a.telefone %}<p class="noprint" style="margin-top:12px"><a href="/ligacoes?numero={{a.telefone}}">📞 Ver ligações deste telefone</a></p>{% endif %}
{% if outros %}<div class="card noprint" style="margin-top:16px"><b>Outros atendimentos deste telefone</b><table>{% for o in outros %}
<tr class="l" onclick="location.href='/atendimento/{{o.id|urlencode}}'"><td>{{o.data_inicio|data}}</td><td>{{o.protocolo}}</td><td>{{o.status}}</td></tr>{% endfor %}</table></div>{% endif %}
<details class="card noprint"><summary>Ver registro original (JSON da API)</summary><pre>{{raw}}</pre></details>"""

TPL_LIG = """<div class="card stats"><div><b>{{'{:,}'.format(stats.n or 0).replace(',','.')}}</b><span class="mut">ligações</span></div>
<div><b>{{(stats.seg or 0)|dur}}</b><span class="mut">horas faladas</span></div>
<div><b>{{stats.ini|data}} → {{stats.fim|data}}</b><span class="mut">período</span></div></div>
<form class="card" method="get">
<div class="grid">
 <div><label>Telefone do cliente</label><input class="w" name="numero" value="{{a.numero or ''}}" placeholder="ex.: 35999998888"></div>
 <div><label>Ramal (origem)</label><input class="w" name="ramal" value="{{a.ramal or ''}}" placeholder="ex.: 4002"></div>
 <div><label>De</label><input class="w" type="date" name="de" value="{{a.de or ''}}"></div>
 <div><label>Até</label><input class="w" type="date" name="ate" value="{{a.ate or ''}}"></div>
</div>
<div class="grid2" style="grid-template-columns:1fr 1fr 1fr auto">
 <div><label>Tipo</label><select class="w" name="tipo"><option value="">Todos</option>{% for x in tipos %}<option {% if a.tipo==x %}selected{% endif %}>{{x}}</option>{% endfor %}</select></div>
 <div><label>Resultado</label><select class="w" name="resultado"><option value="">Todos</option>{% for x in resultados %}<option {% if a.resultado==x %}selected{% endif %}>{{x}}</option>{% endfor %}</select></div>
 <div style="align-self:end"><label><input type="checkbox" name="audio" value="1" {% if a.audio=='1' %}checked{% endif %}> só com conversa gravada</label></div>
 <div style="align-self:end;display:flex;gap:8px"><button>Buscar</button><a href="/ligacoes"><button type="button" class="sec">Limpar</button></a></div>
</div></form>
<div class="card"><div class="mut" style="margin-bottom:8px">{{total}} ligação(ões)</div>
<table><tr><th>Data</th><th>Origem → Destino</th><th class="hide-m">Tipo</th><th class="hide-m">Resultado</th><th>Falado</th><th>Gravação</th></tr>
{% for r in rows %}<tr><td style="white-space:nowrap">{{r.data|data}}</td>
<td>{{r.origem|fone}} → {{r.destino|fone}}{% if r.agente %}<div class="mut">{{r.agente}}</div>{% endif %}</td>
<td class="hide-m">{{r.tipo}}</td><td class="hide-m">{{r.resultado}}</td><td>{{r.seg_falados|dur}}</td>
<td>{% if r.tem_audio %}<audio controls preload="none" src="/gravacao/{{r.arquivo}}.mp3" style="height:32px;max-width:260px"></audio>
<a href="/gravacao/{{r.arquivo}}.mp3" download title="baixar">⬇</a>{% else %}<span class="mut">—</span>{% endif %}</td></tr>{% endfor %}</table>
{% if paginas>1 %}<div class="pag" style="margin-top:12px">{% for p in range(1, paginas+1) %}{% if p==pagina %}<span>{{p}}</span>{% elif p<=3 or p>paginas-2 or (p-pagina)|abs<3 %}<a href="?{{args_sem_p|urlencode}}&p={{p}}">{{p}}</a>{% elif p==4 or p==paginas-2 %}…{% endif %}{% endfor %}</div>{% endif %}
</div>"""

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORTA", 8000)), debug=False)
