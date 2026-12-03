#!/bin/sh
set -eu
app_password="$(cat /run/secrets/app_db_password)"
case "$app_password" in ''|*[!a-zA-Z0-9_-]*) exit 1 ;; esac
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
CREATE ROLE pattern_app LOGIN PASSWORD '${app_password}';
GRANT CONNECT ON DATABASE pattern TO pattern_app;
GRANT USAGE, CREATE ON SCHEMA public TO pattern_app;
SQL
unset app_password
