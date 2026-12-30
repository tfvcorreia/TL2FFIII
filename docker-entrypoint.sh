#!/bin/sh
# Starts as root only to hand the data folder to the app's own user, then gives up root for good
set -e
if [ "$(id -u)" = 0 ]; then
    chown -Rh app:app /app/data
    exec setpriv --reuid=app --regid=app --clear-groups --no-new-privs "$@"
fi
exec "$@"
