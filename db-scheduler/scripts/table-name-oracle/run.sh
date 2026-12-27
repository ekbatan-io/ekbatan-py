#!/usr/bin/env bash
# The port against Java db-scheduler 16.12.0 on a schema-qualified table name: each side's client
# schedules a one-time task into `orders_jobs.scheduled_tasks` and each side's scheduler runs it,
# on PostgreSQL (a schema) and MySQL (a database). The PROBE lines must be the same. Needs Docker,
# a JDK (17+) and network access the first time. Starts two containers and removes them after.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
cache="${TABLE_NAME_ORACLE_CACHE:-$here/.cache}"
mkdir -p "$cache/lib"
fetch() { # path sha1
  local jar="$cache/lib/$(basename "$1")"
  if [ ! -f "$jar" ]; then
    curl -sSfL -o "$jar.part" "https://repo1.maven.org/maven2/$1"
    mv "$jar.part" "$jar"
  fi
  echo "$2  $jar" | shasum -a 1 -c --quiet - || { rm -f "$jar"; echo "checksum mismatch: $1" >&2; exit 1; }
}
fetch com/github/kagkarlsson/db-scheduler/16.12.0/db-scheduler-16.12.0.jar 129913568e06c3fd3a3480c896d698653d2fdf74
fetch org/slf4j/slf4j-api/2.0.17/slf4j-api-2.0.17.jar d9e58ac9c7779ba3bf8142aff6c830617a7fe60f
fetch org/postgresql/postgresql/42.7.14/postgresql-42.7.14.jar 0e7c94ce80cb1dd9875ff44ffe6a40a8aaa3eefd
fetch com/mysql/mysql-connector-j/26.10.0/mysql-connector-j-26.10.0.jar 6394cd2713b8bfb8c6692a1ca92bff5ddb939415

pg=table-name-oracle-pg; my=table-name-oracle-my
trap 'docker rm -f "$pg" "$my" >/dev/null 2>&1 || true' EXIT
docker rm -f "$pg" "$my" >/dev/null 2>&1 || true
docker run -d --name "$pg" -e POSTGRES_PASSWORD=probe -p 127.0.0.1::5432 postgres:17-alpine >/dev/null
docker run -d --name "$my" -e MYSQL_ROOT_PASSWORD=probe -p 127.0.0.1::3306 mysql:8.4 >/dev/null
pg_port=$(docker port "$pg" 5432 | head -1 | cut -d: -f2)
my_port=$(docker port "$my" 3306 | head -1 | cut -d: -f2)
for _ in $(seq 60); do docker exec "$pg" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
for _ in $(seq 90); do docker exec "$my" mysqladmin -uroot -pprobe ping 2>/dev/null | grep -q alive && break; sleep 1; done
sleep 3

table=orders_jobs.scheduled_tasks
make_table() { # sqlalchemy-url "statement that makes the schema"
  (cd "$root" && uv run python -c "
import sys
from sqlalchemy import MetaData, create_engine, text
from db_scheduler.jdbc import scheduled_tasks_table
engine = create_engine(sys.argv[1])
with engine.begin() as conn:
    conn.execute(text(sys.argv[2]))
table = scheduled_tasks_table(MetaData(), '$table')
table.metadata.create_all(engine)
engine.dispose()" "$1" "$2")
}
make_table "postgresql+psycopg://postgres:probe@127.0.0.1:$pg_port/postgres" "CREATE SCHEMA orders_jobs"
make_table "mysql+pymysql://root:probe@127.0.0.1:$my_port/mysql" "CREATE DATABASE orders_jobs"
docker exec "$my" mysql -uroot -pprobe -e "CREATE DATABASE app" 2>/dev/null

out="$(mktemp -d)"
run_both() { # name jdbc-url sqlalchemy-url
  java -cp "$cache/lib/*" "$here/TableNameOracle.java" "$2" "$table" 2>/dev/null | grep '^PROBE' > "$out/$1.java"
  (cd "$root" && uv run python "$here/table_name_probe.py" "$3" "$table" 2>/dev/null) | grep '^PROBE' > "$out/$1.python"
  echo "== $1"; cat "$out/$1.java"
  if diff -u "$out/$1.java" "$out/$1.python"; then echo "$1: the port says the same"; else echo "$1: DIFFERENT"; fail=1; fi
}
fail=0
run_both postgres "jdbc:postgresql://127.0.0.1:$pg_port/postgres?user=postgres&password=probe" \
  "postgresql+psycopg://postgres:probe@127.0.0.1:$pg_port/postgres"
run_both mysql "jdbc:mysql://127.0.0.1:$my_port/app?user=root&password=probe" \
  "mysql+pymysql://root:probe@127.0.0.1:$my_port/app"
echo "== where the tables are (none outside orders_jobs)"
docker exec "$pg" psql -U postgres -tAc "SELECT 'postgres public: ' || count(*) FROM information_schema.tables WHERE table_schema = 'public'"
docker exec "$my" mysql -uroot -pprobe -N -e "SELECT concat('mysql app: ', count(*)) FROM information_schema.tables WHERE table_schema = 'app'" 2>/dev/null
exit "$fail"
