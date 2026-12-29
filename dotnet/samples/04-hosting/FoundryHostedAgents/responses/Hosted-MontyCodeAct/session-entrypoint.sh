#!/bin/sh
# Copyright (c) Microsoft. All rights reserved.
set -eu

# Foundry can mount a root-owned session home. Never chown a configurable path, follow
# links, or walk the session tree. A custom workspace must already be accessible to app.
if [ ! -d /home/session ] || [ -L /home/session ]; then
    echo "Expected a mounted directory at /home/session." >&2
    exit 1
fi
chown --no-dereference app:app /home/session
if [ -d /home/session/workspace ] && [ ! -L /home/session/workspace ]; then
    chown --no-dereference app:app /home/session/workspace
fi

exec /usr/bin/setpriv --reuid=app --regid=app --clear-groups --no-new-privs -- \
    /usr/bin/dotnet /app/HostedMontyCodeAct.dll
