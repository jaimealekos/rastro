#!/bin/sh
# Entrega la carpeta de datos al usuario `rastro` y arranca el programa sin privilegios.
# Docker crea ./data como root la primera vez; con otro usuario ya fijado no hay nada que hacer.
set -e
if [ "$(id -u)" = 0 ]; then
  mkdir -p /srv/app/data
  chown -R rastro:rastro /srv/app/data
  export HOME=/home/rastro
  exec setpriv --reuid=rastro --regid=rastro --init-groups "$@"
fi
exec "$@"
