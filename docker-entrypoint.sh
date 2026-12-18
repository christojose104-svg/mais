#!/bin/sh
set -e

if [ "${1:-}" = "gunicorn" ] || [ "${1:-}" = "flask" ]; then
    python database.py
fi

exec "$@"
