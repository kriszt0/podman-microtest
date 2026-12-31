#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
NET=microtest; VOL=microtest-db; SECRET=mt-db-pass
PORT="${PORT:-8080}"; BIND="${BIND:-127.0.0.1}"
URL="http://127.0.0.1:$PORT"
API_REPLICAS="${API_REPLICAS:-2}"; STORE_REPLICAS="${STORE_REPLICAS:-2}"
list() { podman ps -a --filter name='^mt-(web|api|store|db)(-[0-9]+)?$' --format '{{.Names}}'; }

up() {
  podman network exists $NET || podman network create $NET
  podman secret inspect $SECRET >/dev/null 2>&1 ||
    od -An -N16 -tx1 /dev/urandom | tr -d ' \n' | podman secret create $SECRET -
  for s in store api web; do podman build -t localhost/mt-$s ./$s; done
  podman run -d --http-proxy=false --replace --name mt-db --network $NET --network-alias db -v $VOL:/var/lib/mysql \
    --secret $SECRET -e MARIADB_PASSWORD_FILE=/run/secrets/$SECRET -e MARIADB_USER=app \
    -e MARIADB_DATABASE=microtest -e MARIADB_RANDOM_ROOT_PASSWORD=1 docker.io/library/mariadb:11.4
  echo "Várakozás a MariaDB-re (első indításkor tovább tart)..."
  for i in $(seq 60); do
    podman exec mt-db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 && break
    [ $i -lt 60 ] || { echo "A MariaDB nem indult el: podman logs mt-db"; exit 1; }
    sleep 2
  done
  for c in $(list); do [ $c = mt-db ] || podman rm -f $c; done
  for i in $(seq $STORE_REPLICAS); do
    podman run -d --http-proxy=false --name mt-store-$i --hostname store-$i --network $NET --network-alias store \
      --secret $SECRET localhost/mt-store
  done
  for i in $(seq $API_REPLICAS); do
    podman run -d --http-proxy=false --name mt-api-$i --hostname api-$i --network $NET --network-alias api \
      -e STORE_URL=http://lb:9000 localhost/mt-api
  done
  podman run -d --http-proxy=false --name mt-web --network $NET --network-alias web --network-alias lb \
    -p "$BIND:$PORT:80" localhost/mt-web
  echo "Webes felület: http://localhost:$PORT"
}
down() { for c in $(list); do podman rm -f $c; done; podman network rm $NET 2>/dev/null || true; }
smoke() {
  curl -fsS --retry 5 --retry-all-errors --retry-delay 1 "$URL/api/health"; echo
  curl -fsS -X POST "$URL/api/parcels" -d '{"sender":"Teszt","recipient":"Teszt Elek","city":"Szeged","weight":1}'; echo
  curl -fsS "$URL/api/parcels"; echo
  echo -n "DNS az api-1 konténerből, store példányok = "
  podman exec mt-api-1 python -c 'import socket; print(socket.gethostbyname_ex("store")[2])'
  echo -n "DNS a store konténerből, db = "
  podman exec mt-store-1 python -c 'import socket; print(socket.gethostbyname("db"))'
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  stats) podman stats --no-stream $(list) ;;
  load) seq "${2:-500}" | xargs -P "${3:-20}" -I{} curl -s -o /dev/null -w '%{http_code}\n' -X POST "$URL/api/parcels" \
          -d '{"sender":"CLI","recipient":"Teszt Elek","city":"Szeged","weight":1}' | sort | uniq -c ;;
  smoke) smoke ;;
  lbtest) for i in $(seq 20); do curl -fsS "$URL/api/health"; echo; done | grep -o '"host": "[^"]*"' | sort | uniq -c ;;
  status) podman ps -a --filter name='^mt-' ;;
  logs) for c in $(list); do echo "== $c"; podman logs --tail 20 $c; done ;;
  purge) down; podman volume rm -f $VOL; podman secret rm $SECRET 2>/dev/null || true ;;
  db) podman exec -it mt-db sh -c 'mariadb -uapp -p"$(cat /run/secrets/mt-db-pass)" microtest' ;;
  *) echo "Használat: $0 {up|down|smoke|lbtest|status|logs|stats|load [db] [párhuzamos]|db|purge}"; exit 1 ;;
esac
