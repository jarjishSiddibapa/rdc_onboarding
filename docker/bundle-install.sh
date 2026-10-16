#!/usr/bin/env bash
# Sets up RDC Associates Hiring from this bundle. Needs only Docker (with the Compose plugin).
# Copied into the bundle as install.sh by docker/pack.sh.
#
#   ./install.sh                                  # keep the app address from the old machine
#   ./install.sh http://192.168.0.50:5000         # set the address people will use on THIS machine
#
# Refuses to run over a database that already has data.
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1

URL="${1:-}"
if [ -n "$URL" ]; then
  case "$URL" in http://*|https://*) ;; *) echo "The address must start with http:// or https://" >&2; exit 1;; esac
  case "$URL" in *\'*|*\"*|*\\*|*\|*|*' '*) echo "The address contains characters that aren't allowed." >&2; exit 1;; esac
fi

command -v docker >/dev/null 2>&1 || { echo "Docker isn't installed on this machine." >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker isn't running - start it and try again." >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "The Docker Compose plugin is missing ('docker compose version' fails)." >&2; exit 1; }

wait_healthy() {   # $1 = service
  for i in $(seq 1 60); do
    id=$(docker compose ps -q "$1" 2>/dev/null || true)
    if [ -z "$id" ] && [ "$i" -ge 5 ]; then echo "The $1 container isn't running - see: docker compose logs $1" >&2; exit 1; fi
    s=""; [ -n "$id" ] && s=$(docker inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || true)
    [ "$s" = healthy ] && return 0; sleep 3
  done
  echo "$1 did not become healthy - see: docker compose logs $1" >&2; exit 1
}

echo "1/6 Loading the application and database images..."
docker load -i images.tar.gz

[ -f .env.docker ] || cp env.docker .env.docker
[ -z "$URL" ] || sed -i "s|^APP_BASE_URL=.*|APP_BASE_URL=$URL|" .env.docker

echo "2/6 Starting the database..."
docker compose up -d --no-build db >/dev/null
wait_healthy db

EXISTING=$(docker compose exec -T db sh -c 'mysql -N -uroot -p"$MYSQL_ROOT_PASSWORD" -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=\"$MYSQL_DATABASE\" AND table_name=\"users\""' 2>/dev/null | tr -d '\r')
if [ "${EXISTING:-0}" != "0" ]; then
  ROWS=$(docker compose exec -T db sh -c 'mysql -N -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" -e "SELECT COUNT(*) FROM users"' 2>/dev/null | tr -d '\r')
  if [ "${ROWS:-0}" != "0" ]; then
    echo "The database here already has $ROWS user(s). Refusing to overwrite it." >&2
    echo "To start over on purpose:  docker compose down -v   (this DELETES the data), then run this again." >&2
    exit 1
  fi
fi

echo "3/6 Restoring the database..."
docker compose exec -T db sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" --default-character-set=utf8mb4' < db.sql 2>&1 | grep -v "Using a password" || true
if [ -n "$URL" ]; then
  # The address saved in Admin -> Email Settings overrides APP_BASE_URL, so change that one too.
  echo "UPDATE system_config SET \`value\`='$URL' WHERE \`key\`='app_base_url';" \
    | docker compose exec -T db sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"' 2>&1 | grep -v "Using a password" || true
fi

echo "4/6 Starting the app..."
docker compose up -d --no-build app >/dev/null
wait_healthy app

echo "5/6 Candidate documents..."
if [ -n "$(ls -A uploads 2>/dev/null)" ]; then
  tar -C uploads -cf - . | docker compose exec -T app tar -C /app/app/static/uploads -xf -
  echo "    $(docker compose exec -T app sh -c 'ls /app/app/static/uploads | wc -l' | tr -d '\r') files in place"
else echo "    (none in the bundle)"; fi

echo "6/6 Truein cache..."
if [ -n "$(ls -A instance 2>/dev/null)" ]; then
  tar -C instance -cf - . | docker compose exec -T app tar -C /app/instance -xf -
  echo "    copied"
else echo "    (none - the app will pull it itself)"; fi

echo
echo "Done. Open http://localhost:5000 on this machine and log in as before."
[ -n "$URL" ] || echo "Set Admin -> Email Settings -> App address to this machine's address (or run install.sh with it)."
echo "Switch the OLD install off - two live copies would both push hires to Truein."
echo "Then delete this bundle folder and the .tar file: they hold personal data and passwords."
echo "From now on, in this folder:  docker compose up -d | down | logs -f app"
