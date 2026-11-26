#!/bin/sh
# Starts Postgres with TLS on and plain-text network connections refused.
#
# On first start it makes a certificate for this install (kept in the data
# volume, so it survives restarts); the app connects with sslmode=require,
# which encrypts the connection. Then it hands over to the image's own
# entrypoint, which creates the database on first run as usual.
set -eu

TLS_DIR=/var/lib/postgresql/data/tls

if [ ! -s "$TLS_DIR/server.key" ] || [ ! -s "$TLS_DIR/server.crt" ]; then
    mkdir -p "$TLS_DIR"
    openssl req -new -x509 -days 3650 -nodes \
        -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
        -subj "/CN=medconcierge-db" \
        -addext "subjectAltName=DNS:db,DNS:localhost" \
        -keyout "$TLS_DIR/server.key" -out "$TLS_DIR/server.crt" 2>/dev/null
    echo "Made a TLS certificate for the database in $TLS_DIR"
fi
chown -R postgres:postgres "$TLS_DIR"
chmod 700 "$TLS_DIR"
chmod 600 "$TLS_DIR/server.key"
chmod 644 "$TLS_DIR/server.crt"

exec docker-entrypoint.sh postgres \
    -c ssl=on \
    -c ssl_cert_file="$TLS_DIR/server.crt" \
    -c ssl_key_file="$TLS_DIR/server.key" \
    -c ssl_min_protocol_version=TLSv1.2 \
    -c password_encryption=scram-sha-256 \
    -c hba_file=/etc/postgresql/pg_hba.conf \
    "$@"
