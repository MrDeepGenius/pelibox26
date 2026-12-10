#!/bin/bash
# Railway start script v3 - 2024-12-01
set -e

mkdir -p ./data

# Buscar la DB del repo en distintos paths posibles
REPO_DB=""
for path in "/app/data/cuevana.db" "./data/cuevana.db" "data/cuevana.db"; do
  if [ -f "$path" ]; then
    REPO_DB="$path"
    break
  fi
done

echo "Working dir: $(pwd)"
echo "Repo DB encontrada: $REPO_DB"

if [ ! -f ./data/cuevana.db ]; then
  if [ -n "$REPO_DB" ]; then
    echo "Copiando DB desde $REPO_DB a ./data/cuevana.db ..."
    cp "$REPO_DB" ./data/cuevana.db
    echo "OK: $(du -sh ./data/cuevana.db)"
  else
    echo "WARN: no hay DB en el repo, arrancando vacia"
  fi
else
  REPO_SIZE=$(stat -c%s "$REPO_DB" 2>/dev/null || echo 0)
  DATA_SIZE=$(stat -c%s ./data/cuevana.db 2>/dev/null || echo 0)
  echo "DB existente: $DATA_SIZE bytes | Repo: $REPO_SIZE bytes"
  if [ -n "$REPO_DB" ] && [ "$REPO_SIZE" -gt "$DATA_SIZE" ]; then
    echo "Repo tiene mas datos, actualizando ./data/cuevana.db ..."
    cp "$REPO_DB" ./data/cuevana.db
    echo "Actualizada: $(du -sh ./data/cuevana.db)"
  fi
fi

exec python app.py
