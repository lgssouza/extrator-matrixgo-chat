FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DADOS_DIR=/app/dados TZ=America/Sao_Paulo

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tzdata curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1000 app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py extrator.py importar.py telefonia.py entrypoint.sh ./
RUN chmod +x entrypoint.sh && mkdir -p /app/dados && chown -R app:app /app

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD curl -fsS http://127.0.0.1:8000/saude || exit 1

ENTRYPOINT ["./entrypoint.sh"]
CMD ["web"]
