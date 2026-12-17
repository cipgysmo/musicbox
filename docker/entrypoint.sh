#!/bin/sh
# musicbox container entrypoint.
# Runs as the user given by PUID/PGID (default 568:568 = the TrueNAS "apps" user),
# creating that user first when the container happens to start as root.
set -e

PUID="${PUID:-568}"
PGID="${PGID:-568}"
DATA="${MUSICBOX_DATA:-/data/state}"
LIBRARY="${MUSICBOX_LIBRARY:-/data/music}"

mkdir -p "$DATA" 2>/dev/null || true
mkdir -p "$LIBRARY" 2>/dev/null || {
    echo "musicbox: cannot create $LIBRARY - check the dataset mount and its permissions" >&2
}

if [ "$(id -u)" = "0" ]; then
    getent group "$PGID" >/dev/null 2>&1 || groupadd -g "$PGID" musicbox
    getent passwd "$PUID" >/dev/null 2>&1 || useradd -u "$PUID" -g "$PGID" -M -s /bin/sh musicbox
    # Only the small app-state dir is chowned; the music dataset keeps its TrueNAS ACLs.
    chown -R "$PUID:$PGID" "$DATA" 2>/dev/null || \
        echo "musicbox: could not chown $DATA to $PUID:$PGID" >&2
    echo "musicbox: starting as $PUID:$PGID"
    exec su -m -s /bin/sh "$PUID" -c "exec python -m musicbox"
fi

exec python -m musicbox
