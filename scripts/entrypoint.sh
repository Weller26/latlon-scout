#!/bin/sh
set -eu

mkdir -p /app/data
if [ "$(id -u)" = 0 ]; then
    if [ "$(stat -c %u /app/data)" = 0 ]; then
        chown appuser:appuser /app/data
    fi
    export HOME=/home/appuser USER=appuser LOGNAME=appuser
    exec setpriv --reuid=appuser --regid=appuser --clear-groups -- "$@"
fi

exec "$@"
