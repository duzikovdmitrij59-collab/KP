#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v app_password="$APP_DB_PASSWORD" <<'SQL'
CREATE ROLE pattern_app LOGIN PASSWORD :'app_password';
GRANT CONNECT ON DATABASE pattern TO pattern_app;
GRANT USAGE, CREATE ON SCHEMA public TO pattern_app;
SQL
