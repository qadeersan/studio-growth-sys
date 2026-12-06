#!/bin/sh
# Starts a throwaway Postgres 15+ on port 54329: a local install if there is one, otherwise Docker.
set -e; export LC_ALL=C
for dir in /opt/homebrew/opt/postgresql@1[5-9]/bin /usr/local/opt/postgresql@1[5-9]/bin /usr/lib/postgresql/1[5-9]/bin; do
  [ -x "$dir/initdb" ] && PG="$dir"
done
if [ -n "$PG" ]; then
  [ -d .pg ] || "$PG/initdb" -D .pg -E UTF8 -U postgres -A trust >/dev/null
  "$PG/pg_ctl" -D .pg status >/dev/null || "$PG/pg_ctl" -D .pg -w -l .pg/log -o "-p 54329 -k /tmp -c listen_addresses=localhost" start >/dev/null
  SQL="$PG/psql -h localhost -p 54329 -U postgres"
else
  docker start studio-growth-db >/dev/null 2>&1 || docker run -d --name studio-growth-db -p 127.0.0.1:54329:5432 -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17 >/dev/null
  SQL="docker exec studio-growth-db psql -U postgres"
  until $SQL -c "select 1" >/dev/null 2>&1; do sleep 1; done
fi
for name in studio_growth studio_growth_demo studio_growth_test; do
  $SQL -tc "select 1 from pg_database where datname = '$name'" | grep -q 1 || $SQL -qc "create database $name"
done
