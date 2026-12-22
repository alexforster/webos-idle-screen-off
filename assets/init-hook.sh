#!/bin/sh
# Boot hook for Idle Screen Off. Symlinked into init.d by apply.sh.
APP_DIR="/media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff"
APPLY="$APP_DIR/assets/apply.sh"
TARGET="/usr/palm/applications/com.webos.app.screensaver"
LOG="/var/lib/webosbrew/idlescreenoff.log"

if [ ! -x "$APPLY" ]; then
    echo "target missing: $APPLY; stopping" >> "$LOG"
    exit 0
fi
if [ ! -d "$TARGET" ]; then
    echo "target missing: $TARGET; stopping" >> "$LOG"
    exit 0
fi

(
    "$APPLY" boot-apply
    result=$?
    if [ "$result" -ne 0 ]; then
        echo "boot apply failed (exit $result)" >&2
    fi
    exit "$result"
) >> "$LOG" 2>&1 < /dev/null &
exit 0
