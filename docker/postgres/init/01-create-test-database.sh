#!/bin/sh
# Runs once, when the PostgreSQL volume is first initialised.
# Creates "<POSTGRES_DB>_test" for the automated test suite, owned by the same local user.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
	CREATE DATABASE "${POSTGRES_DB}_test" OWNER "$POSTGRES_USER";
EOSQL
