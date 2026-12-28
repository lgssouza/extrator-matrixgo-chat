#!/bin/sh
# Ponto de entrada único: o mesmo container sobe o site ou roda os comandos do extrator.
#   web                      -> sobe o site (padrão)
#   sondar --data AAAA-MM-DD -> testa 1 dia da API
#   extrair --inicio ...     -> baixa o período
#   midias                   -> baixa os anexos
#   importar                 -> (re)monta o banco de busca
#   tudo --inicio AAAA-MM-DD -> extrair + midias + importar em sequência
set -e
cmd="${1:-web}"; [ $# -gt 0 ] && shift
case "$cmd" in
  web)
    exec gunicorn -w "${WORKERS:-2}" -b 0.0.0.0:8000 --timeout 120 --access-logfile - app:app ;;
  sondar|diagnosticar|extrair|midias|por-atendimento)
    exec python extrator.py "$cmd" "$@" ;;
  importar)
    exec python importar.py ;;
  tel-extrair|tel-audios|tel-importar|tel-tudo)
    exec python telefonia.py "${cmd#tel-}" "$@" ;;
  tudo)
    python extrator.py extrair "$@"
    python extrator.py midias
    exec python importar.py ;;
  *)
    exec "$cmd" "$@" ;;
esac
