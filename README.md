# Extrator MatrixGO Chat

Faz o backup do histórico de atendimentos (WhatsApp e outros canais) do **Matrix OMINI / Chatbots & IA** pela API pública `/rest/v2/exportMulti`, e deixa um **site com login** para pesquisar as conversas depois do cancelamento da plataforma.

```
extrator.py   → baixa da API dia a dia e guarda o JSON bruto (dados/raw/)
                 + baixa os anexos: imagens, áudios, PDFs (dados/midias/)
importar.py   → monta o banco SQLite com busca full-text (dados/atendimentos.db)
app.py        → site de busca: texto, telefone, protocolo, CPF, período, atendente, status
```

Tudo fica na pasta `dados/`. **Faça backup dessa pasta.** Os arquivos em `dados/raw/` são a cópia original e permitem recriar o banco a qualquer momento.

---

## Rodando no servidor (Docker)

Pré-requisito: Docker com o plugin Compose (`docker compose version`).

### 1. Baixar e configurar
```bash
git clone https://github.com/lgssouza/extrator-matrixgo-chat.git
cd extrator-matrixgo-chat
cp .env.exemplo .env
nano .env        # MATRIX_URL, MATRIX_TOKEN, APP_SENHA, APP_SECRET, DOMINIO
mkdir -p dados && sudo chown 1000:1000 dados     # o container roda como usuário 1000
docker compose build
```
O token fica na plataforma em **Sistema > Configurações > aba Integrações**.
Para gerar o `APP_SECRET`: `openssl rand -hex 32`.

### 2. Testar a API com um dia
```bash
docker compose run --rm extrator sondar --data 2026-12-10
```
O comando mostra a estrutura da resposta e grava `dados/sondagem.json`. A Matrix não documenta o formato de retorno do exportMulti, então confira se aparecem as mensagens, o telefone e o protocolo.
- Se der erro de conta, preencha `MATRIX_CONTA`.
- Se der **erro de autorização** ("Faltando autorizacao" / "sem autorizacao"), rode o diagnóstico:
  ```bash
  docker compose run --rm extrator diagnosticar
  ```
  Ele testa v2/v1, token puro, `Bearer` e o login pelo `/rest/v2/authuser` (preencha `MATRIX_LOGIN` e `MATRIX_CHAVE` para esse teste). No fim, diz o que colocar em `MATRIX_API_VERSAO` e `MATRIX_AUTH`.

### 3. Extrair tudo (antes de cancelar)
```bash
# extrai + baixa mídias + monta o banco, numa tacada só (roda em segundo plano)
docker compose run -d --name extracao extrator tudo --inicio 2021-01-01
docker logs -f extracao
```
Ou passo a passo:
```bash
docker compose run --rm extrator extrair --inicio 2021-01-01   # --fim AAAA-MM-DD (padrão: hoje)
docker compose run --rm extrator midias
docker compose run --rm extrator importar
```
- **Pode retomar.** Se cair, rode o mesmo comando de novo e ele pula os dias já baixados (para forçar, use `--refazer`).
- Para guardar também as pesquisas de satisfação, use `--tipo attendance_detail survey`.
- **Baixe as mídias antes do cancelamento.** Os links dos anexos são servidores da Matrix.
- Compare o total de alguns meses com o relatório da própria plataforma.

### 4. Subir o site

**Opção A: com HTTPS automático (Caddy + Let's Encrypt).** O DNS de `DOMINIO` precisa apontar para o servidor e as portas 80/443 precisam estar livres.
```bash
docker compose --profile https up -d
```
Acesse `https://SEU_DOMINIO`.

**Opção B: atrás de um Nginx/proxy que você já tem.**
```bash
docker compose up -d web
```
O site escuta em `127.0.0.1:8000`. Aponte o proxy para lá. Para expor a porta direto (não recomendado sem HTTPS), use `PORTA_LOCAL=0.0.0.0:8000` no `.env`.

### Operação
```bash
docker compose ps                      # status e healthcheck
docker compose logs -f web             # logs do site
docker compose run --rm extrator importar   # depois de nova extração; o site pega o banco novo sem reiniciar
git pull && docker compose build && docker compose up -d   # atualizar o código
tar czf backup-matrix-$(date +%F).tar.gz dados/            # backup
```

---

## Telefonia (gravações de ligações)

O mesmo sistema também guarda as ligações do painel de telefonia (SmartTalk / Voice & Bots). A lista vem da API `restRastreabilidade.php`, e as gravações (MP3) vêm de `/public/gravacoes/`.

1. No `.env`, preencha `TEL_URL` (ex.: `https://17546.talk.matrixdobrasil.ai`) e `TEL_TOKEN` (Configurações do painel de telefonia).
2. Extraia, baixe as gravações e monte o banco:
   ```bash
   docker compose run -d --name telefonia extrator tel-tudo --inicio 2026-10-01
   docker logs -f telefonia
   ```
   Comandos separados: `tel-extrair --inicio ...`, `tel-audios`, `tel-importar`. Todos podem ser retomados.
3. No site, a aba **Ligações** busca por telefone do cliente, ramal, período, tipo (entrada/saída) e resultado, e toca ou baixa as gravações. A tela de cada conversa do WhatsApp tem o link "Ver ligações deste telefone".

## Busca
- **Texto das conversas:** procura palavras pelo começo e ignora acentos (`cancel` → "cancelamento", `roca` → "roça"). Use aspas para a frase exata: `"segunda via"`.
- **Telefone / protocolo / nome / CPF / e-mail:** o telefone pode ir com ou sem máscara.
- Cada conversa aparece no formato do WhatsApp, com os anexos, os outros atendimentos do mesmo número, o JSON original e a opção de imprimir/salvar em PDF.

## Rodar sem Docker
```bash
pip install -r requirements.txt
cp .env.exemplo .env
python extrator.py sondar --data 2026-12-10
python extrator.py extrair --inicio 2021-01-01 && python extrator.py midias && python importar.py
python app.py            # http://localhost:8000
```

## Segurança / LGPD
As conversas têm dados pessoais (nome, telefone, CPF). Por isso:
- use uma senha forte em `APP_SENHA`;
- publique só com HTTPS;
- não versione o `.env` nem a pasta `dados/` (os dois já estão no `.gitignore`).
