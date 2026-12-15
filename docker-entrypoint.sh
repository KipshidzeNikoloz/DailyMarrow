#!/bin/sh
# Start the server as the unprivileged "marrow" user.
#
# The container starts as root only long enough to make sure the data folder
# (usually a Docker volume) belongs to that user. Volumes created by older
# images were written by root, so this keeps upgrades working without any
# manual chown. If the container is already started as a non-root user
# (docker run --user ...), the server simply runs as that user.
set -e

NEWS_DIR="${NEWS_DIR:-/data}"
export NEWS_DIR

if [ "$(id -u)" = "0" ]; then
    mkdir -p "$NEWS_DIR"
    if [ "$(stat -c '%u:%g' "$NEWS_DIR" 2>/dev/null)" != "10001:10001" ]; then
        chown -R marrow:marrow "$NEWS_DIR"
    else
        # Fast path: only touch direct children that still have the wrong
        # owner, instead of recursively walking the whole data directory.
        find "$NEWS_DIR" -mindepth 1 -maxdepth 1 \
            \( ! -uid 10001 -o ! -gid 10001 \) \
            -exec chown -R marrow:marrow {} + 2>/dev/null || true
    fi
    exec setpriv --reuid=marrow --regid=marrow --init-groups "$@"
fi
exec "$@"
