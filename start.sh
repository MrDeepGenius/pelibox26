#!/bin/bash
# Si el volumen /data existe pero la DB no está, copiamos la del repo
mkdir -p /data

if [ ! -f /data/cuevana.db ]; then
  echo "DB no encontrada en /data — copiando desde el repo..."
  cp data/cuevana.db /data/cuevana.db
  echo "DB copiada OK"
fi

exec python app.py
