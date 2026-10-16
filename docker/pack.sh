#!/usr/bin/env bash
# Build ONE file that sets this whole application up on any machine that has only Docker installed
# (no git, no GitHub, no project folder, no Python, no MySQL needed over there).
#
# The file holds: the app image and the MySQL image (the application itself), your database, the
# candidate documents, the Truein cache, .env.docker, and an install script.
#
#   ./docker/pack.sh                                  # from the running Docker stack on this machine
#   ./docker/pack.sh --sql backups/rdc_onboarding-XXXX.sql [--uploads app/static/uploads]
#                                                     # from a plain .sql backup (the current non-Docker install)
#
# Needs .env.docker in the project folder. Result: rdc-bundle-<date>.tar in the project folder.
# It contains personal data and passwords: move it over a trusted channel and delete it afterwards.
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1            # stop Git Bash on Windows rewriting /app/... paths

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }
SQL=""; UPLOADS=""
if [ "${1:-}" = "--sql" ]; then
  [ -n "${2:-}" ] && [ -f "$2" ] || usage
  SQL=$2; shift 2
  if [ "${1:-}" = "--uploads" ]; then [ -d "${2:-}" ] || usage; UPLOADS=$2; fi
elif [ -n "${1:-}" ]; then usage; fi

[ -f .env.docker ] || { echo "No .env.docker here - copy .env.docker.example to .env.docker and fill it in first." >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker isn't running - start Docker Desktop and try again." >&2; exit 1; }
if [ -z "$SQL" ]; then
  for s in db app; do
    docker compose ps --status running --services | grep -qx "$s" || { echo "The $s container isn't running (docker compose up -d), or use --sql with a backup file." >&2; exit 1; }
  done
fi

NAME="rdc-bundle-$(date +%Y%m%d-%H%M%S)"
rm -rf "$NAME"; mkdir -p "$NAME/uploads" "$NAME/instance"
trap 'rm -rf "$NAME"' EXIT

echo "1/6 Building the application image from the code in this folder..."
docker compose build app
docker image inspect mysql:9.5 >/dev/null 2>&1 || docker pull mysql:9.5

echo "2/6 Saving both images (this is the application) - a few minutes..."
docker save rdc-hiring:latest mysql:9.5 | gzip > "$NAME/images.tar.gz"

echo "3/6 Database..."
if [ -n "$SQL" ]; then
  cp "$SQL" "$NAME/db.sql"
else
  docker compose exec -T db sh -c 'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers --default-character-set=utf8mb4 --databases "$MYSQL_DATABASE"' 2>/dev/null > "$NAME/db.sql"
fi
tail -n 3 "$NAME/db.sql" | grep -q "Dump completed" || { echo "Database dump looks incomplete - aborting." >&2; exit 1; }

echo "4/6 Candidate documents and Truein cache..."
if [ -n "$SQL" ]; then
  [ -n "$UPLOADS" ] && cp -R "$UPLOADS"/. "$NAME/uploads/" || echo "    (no --uploads given: old requests' documents won't open on the new machine)"
else
  docker compose exec -T app tar -C /app/app/static/uploads -cf - . | tar -xf - -C "$NAME/uploads"
  docker compose exec -T app tar -C /app/instance -cf - . | tar -xf - -C "$NAME/instance"
fi

echo "5/6 Settings and install script..."
cp .env.docker "$NAME/env.docker"
# The same compose file, minus "build: ." - over there the image is loaded, never built.
sed -e '/^    build: \.[[:space:]]*$/d' docker-compose.yml > "$NAME/docker-compose.yml"
sed 's/\r$//' docker/bundle-install.sh > "$NAME/install.sh"
chmod +x "$NAME/install.sh"

echo "6/6 Packing..."
tar -cf "$NAME.tar" "$NAME"
chmod 600 "$NAME.tar" 2>/dev/null || true
echo
echo "Done: $NAME.tar  ($(du -h "$NAME.tar" | cut -f1))"
echo "On the new machine (only Docker needed):"
echo "    tar -xf $NAME.tar && cd $NAME && ./install.sh http://<new-machine-address>:5000"
