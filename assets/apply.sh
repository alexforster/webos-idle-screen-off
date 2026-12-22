#!/bin/sh
set -e

APP_ID="com.webos.app.screensaver"
APP_DIR="/usr/palm/applications/$APP_ID"
MODE="${1-apply}"
if [ "$MODE" = uninstall-revert ]; then
    # The watcher supplies the already-resolved assets path with the saved script.
    ASSETS_DIR="${2-}"
    case "$ASSETS_DIR" in
        /developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets|\
        /media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets) ;;
        *) echo "uninstall: invalid assets path" >&2; exit 1 ;;
    esac
    SOURCE_DEV="${3-}"
    SOURCE_INO="${4-}"
    case "$SOURCE_DEV:$SOURCE_INO" in
        *[!0-9:]*|:*|*:) echo "uninstall: invalid mount identity" >&2; exit 1 ;;
    esac
else
    SCRIPT="$(realpath "$0")"
    ASSETS_DIR="$(dirname "$SCRIPT")"
fi
SRC="$ASSETS_DIR/screensaver"
HOOK_SRC="$ASSETS_DIR/init-hook.sh"
HOOK="/var/lib/webosbrew/init.d/50-idlescreenoff"
SAM="luna://com.webos.applicationManager"
SETTINGS="luna://com.webos.settingsservice"
WATCHER="$ASSETS_DIR/uninstall-watcher.py"
LOCK="/var/lib/webosbrew/idlescreenoff.lock"
SAM_PENDING=0

preflight_mount() {
    if ! findmnt -n -o SOURCE -M / >/dev/null 2>&1; then
        echo "preflight: findmnt with working -M support is required" >&2
        return 1
    fi
}

lock_mutation() {
    if ! command -v python3 >/dev/null 2>&1; then
        echo "lock: python3 is required" >&2
        return 1
    fi
    if ! mkdir -p /var/lib/webosbrew || ! : >> "$LOCK"; then
        echo "lock: cannot open $LOCK" >&2
        return 1
    fi
    exec 9>>"$LOCK"
    python3 -c '
import sys
try:
    import fcntl
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except (OSError, ImportError) as e:
    print("lock: cannot acquire lifecycle lock: " + str(e), file=sys.stderr)
    sys.exit(1)
' || return 1
}

release_sam() {
    release_i=1
    while [ "$release_i" -le 5 ]; do
        if release_out="$(luna "$SAM/releaseBlockSystemApp" "{\"id\":\"$APP_ID\"}")" &&
            release_value="$(printf '%s\n' "$release_out" | json_field returnValue 2>/dev/null)" &&
            [ "$release_value" = true ]; then
            SAM_PENDING=0
            return 0
        fi
        sleep 1
        release_i=$((release_i + 1))
    done
    echo "SAM releaseBlockSystemApp failed; SAM may still be blocked; retry releaseBlockSystemApp for $APP_ID" >&2
    return 1
}

cleanup_sam() {
    if [ "$SAM_PENDING" = 1 ]; then
        echo "SAM cleanup: attempting releaseBlockSystemApp" >&2
        release_sam || true
    fi
}

interrupted() {
    trap - HUP INT TERM
    echo "lifecycle interrupted; state may be partial" >&2
    exit 1
}

trap cleanup_sam 0
trap interrupted HUP INT TERM


luna() {
    luna-send -t 1 -f "$1" "$2" </dev/null 2>&1
}

json_field() {
    python3 -c '
import json
import sys

s = sys.stdin.read()
i = s.find("payload")
if i >= 0:
    s = s[i + 7:]
dec = json.JSONDecoder()
obj = None
for j, c in enumerate(s):
    if c == "{":
        try:
            obj = dec.raw_decode(s[j:])[0]
            break
        except Exception:
            pass
if obj is None:
    sys.exit(1)
keys = sys.argv[1:]
require_string = keys[:1] == ["--string"]
require_bool = keys[:1] == ["--bool"]
if require_string or require_bool:
    keys = keys[1:]
for k in keys:
    if not isinstance(obj, dict) or k not in obj:
        sys.exit(1)
    obj = obj[k]
if require_string and not isinstance(obj, str):
    sys.exit(1)
if require_bool and not isinstance(obj, bool):
    sys.exit(1)
if isinstance(obj, bool):
    print("true" if obj else "false")
elif obj is None:
    print("null")
else:
    print(obj)
' "$@"
}

luna_json() {
    uri="$1"
    payload="$2"
    shift 2
    response="$(luna "$uri" "$payload")" || return 1
    printf '%s\n' "$response" | json_field "$@"
}

sam_ready() {
    v="$(luna_json "$SAM/getAppInfo" "{\"id\":\"$APP_ID\"}" returnValue 2>/dev/null || true)"
    [ "$v" = true ]
}

wait_sam() {
    i=1
    while [ "$i" -le 30 ]; do
        sam_ready && return 0
        sleep 1
        i=$((i + 1))
    done
    return 1
}

app_type() {
    luna_json "$SAM/getAppInfo" "{\"id\":\"$APP_ID\"}" appInfo type 2>/dev/null || true
}

reread_sam() {
    want="$1"
    block_ok=0
    SAM_PENDING=1
    if block_out="$(luna "$SAM/blockSystemApp" "{\"id\":\"$APP_ID\",\"forceBlockSystemApp\":false}")" &&
        block_value="$(printf '%s\n' "$block_out" | json_field returnValue 2>/dev/null)" &&
        [ "$block_value" = true ]; then
        block_ok=1
    else
        echo "SAM blockSystemApp failed: ${block_out:-no response}" >&2
    fi
    release_sam || return 1
    [ "$block_ok" = 1 ] || return 1
    i=1
    while [ "$i" -le 20 ]; do
        [ "$(app_type)" = "$want" ] && return 0
        sleep 1
        i=$((i + 1))
    done
    echo "SAM did not reread manifest as type=$want (current=$(app_type))" >&2
    return 1
}

set_enabled() {
    v="$(luna_json "$SETTINGS/setSystemSettings" "{\"category\":\"general\",\"settings\":{\"screenSaverEnabled\":\"$1\"}}" --bool returnValue 2>/dev/null || true)"
    [ "$v" = true ] || return 1
    enabled_out="$(luna "$SETTINGS/getSystemSettings" '{"category":"general","keys":["screenSaverEnabled"]}')" || return 1
    v="$(printf '%s\n' "$enabled_out" | json_field --bool returnValue 2>/dev/null)" || return 1
    [ "$v" = true ] || return 1
    v="$(printf '%s\n' "$enabled_out" | json_field --string settings screenSaverEnabled 2>/dev/null)" || return 1
    [ "$v" = "$1" ]
}

set_timer() {
    if ! timer_out="$(luna "$SETTINGS/setSystemSettings" "{\"category\":\"option\",\"settings\":{\"screenSaverTimer\":\"$1\",\"checkChangedScreenSaverTimerByUser\":\"user\"}}")"; then
        echo "timer: setSystemSettings request failed: ${timer_out:-no response}" >&2
        return 1
    fi
    if ! timer_value="$(printf '%s\n' "$timer_out" | json_field --bool returnValue 2>/dev/null)" || [ "$timer_value" != true ]; then
        echo "timer: setSystemSettings rejected or returned an invalid response: ${timer_out:-no response}" >&2
        return 1
    fi
    if ! timer_out="$(luna "$SETTINGS/getSystemSettings" '{"category":"option","keys":["screenSaverTimer","checkChangedScreenSaverTimerByUser"]}')"; then
        echo "timer: getSystemSettings request failed: ${timer_out:-no response}" >&2
        return 1
    fi
    if ! timer_value="$(printf '%s\n' "$timer_out" | json_field --bool returnValue 2>/dev/null)" || [ "$timer_value" != true ]; then
        echo "timer: getSystemSettings rejected or returned an invalid response: ${timer_out:-no response}" >&2
        return 1
    fi
    if ! timer_value="$(printf '%s\n' "$timer_out" | json_field --string settings screenSaverTimer 2>/dev/null)" ||
        ! timer_user="$(printf '%s\n' "$timer_out" | json_field --string settings checkChangedScreenSaverTimerByUser 2>/dev/null)"; then
        echo "timer: getSystemSettings did not return both settings as strings" >&2
        return 1
    fi
    if [ "$timer_value" != "$1" ] || [ "$timer_user" != user ]; then
        echo "timer: settings readback mismatch (screenSaverTimer=$timer_value, checkChangedScreenSaverTimerByUser=$timer_user; expected $1, user)" >&2
        return 1
    fi
}

get_timer() {
    timer_out="$(luna "$SETTINGS/getSystemSettings" '{"category":"option","keys":["screenSaverTimer"]}')" || return 1
    timer_value="$(printf '%s\n' "$timer_out" | json_field --bool returnValue 2>/dev/null)" || return 1
    [ "$timer_value" = true ] || return 1
    printf '%s\n' "$timer_out" | json_field --string settings screenSaverTimer 2>/dev/null
}

inspect_mount() {
    MOUNT_STATE=unknown
    mount_count="$(python3 -c '
import re
import sys
try:
    with open("/proc/self/mountinfo") as f:
        count = sum(1 for line in f if re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), line.split()[4]) == sys.argv[1])
    print(count)
except (OSError, IndexError) as e:
    print("mount inspection failed: " + str(e), file=sys.stderr)
    sys.exit(1)
' "$APP_DIR")" || return 1
    case "$mount_count" in
        0) MOUNT_STATE=none; return 0 ;;
        1) ;;
        *) echo "mount: multiple mounts at $APP_DIR; refusing to change them" >&2; return 1 ;;
    esac
    current="$(findmnt -n -o SOURCE -M "$APP_DIR")" || {
        echo "mount: cannot determine source at $APP_DIR" >&2
        return 1
    }
    if [ "$MODE" = uninstall-revert ]; then
        if ! python3 -c 'import os, sys; s = os.stat(sys.argv[1]); sys.exit(0 if (s.st_dev, s.st_ino) == (int(sys.argv[2]), int(sys.argv[3])) else 1)' "$APP_DIR" "$SOURCE_DEV" "$SOURCE_INO"; then
            echo "mount: source identity does not match the saved replacement; refusing to change it" >&2
            return 1
        fi
        MOUNT_STATE=owned
        return 0
    fi
    case "$current" in
        *'[/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets/screensaver]'|\
        *'[/media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets/screensaver]'|\
        '/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets/screensaver'|\
        '/media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff/assets/screensaver')
            MOUNT_STATE=owned ;;
        *) echo "mount: unknown source at $APP_DIR: $current; refusing to change it" >&2; return 1 ;;
    esac
}

mount_target() {
    inspect_mount || return 1
    if [ "$MOUNT_STATE" = owned ]; then
        echo "already mounted"
        return 0
    fi
    if ! mount --bind "$SRC" "$APP_DIR"; then
        echo "mount: bind mount failed" >&2
        return 1
    fi
    inspect_mount || return 1
    if [ "$MOUNT_STATE" != owned ]; then
        echo "mount: bind mount could not be verified" >&2
        return 1
    fi
    echo "mounted $SRC -> $APP_DIR"
}

check_hook() {
    if [ -L "$HOOK" ]; then
        hook_target="$(readlink "$HOOK")" || return 1
        if [ "$hook_target" = "$HOOK_SRC" ]; then
            return 0
        fi
    elif [ ! -e "$HOOK" ]; then
        return 0
    fi
    echo "hook: foreign entry at $HOOK; refusing to change it" >&2
    return 1
}

install_hook() {
    [ -x "$HOOK_SRC" ] || { echo "hook: missing or non-executable source $HOOK_SRC" >&2; return 1; }
    mkdir -p /var/lib/webosbrew/init.d || return 1
    check_hook || return 1
    if [ -L "$HOOK" ]; then
        echo "hook already installed"
    else
        python3 -c 'import os, sys; os.symlink(sys.argv[1], sys.argv[2])' "$HOOK_SRC" "$HOOK" || { echo "hook: installation failed" >&2; return 1; }
    fi
}

remove_hook() {
    check_hook || return 1
    if [ -L "$HOOK" ]; then
        rm "$HOOK" || { echo "hook: removal failed" >&2; return 1; }
        echo "hook removed"
    else
        echo "hook not installed"
    fi
}

show_status() {
    if findmnt -n -o SOURCE -M "$APP_DIR" >/dev/null 2>&1; then
        echo "mount: $(findmnt -n -o SOURCE -M "$APP_DIR" 2>/dev/null)"
    elif inspect_mount && [ "$MOUNT_STATE" = none ]; then
        echo "mount: stock"
    else
        echo "mount: unavailable"
    fi
    echo "sam_type: $(app_type)"
    hook_path="$(readlink "$HOOK" 2>/dev/null || true)"
    if [ -z "$hook_path" ] && [ -e "$HOOK" ]; then
        hook_path="$HOOK"
    fi
    echo "hook: ${hook_path:-none}"
    enabled="$(luna_json "$SETTINGS/getSystemSettings" '{"category":"general","keys":["screenSaverEnabled"]}' settings screenSaverEnabled 2>/dev/null || true)"
    echo "screenSaverEnabled: ${enabled:-unknown}"
    timer="$(get_timer 2>/dev/null || true)"
    echo "screenSaverTimer: ${timer:-unknown}"
}

failed() {
    echo "$MODE: $1 failed; state may be partial. Run status, then retry apply or revert." >&2
    show_status >&2
    return 1
}

usage() {
    echo "usage: $0 [status|apply [3|10|20|30]|revert]" >&2
    exit 2
}

case "$MODE" in
    apply)
        [ "$#" -le 2 ] || usage
        if [ "$#" -eq 2 ]; then
            case "$2" in 3|10|20|30) ;; *) usage ;; esac
        fi
        ;;
    boot-apply) [ "$#" -eq 1 ] || usage ;;
    status|revert) [ "$#" -eq 1 ] || usage ;;
    uninstall-revert) [ "$#" -eq 4 ] || usage ;;
    *) usage ;;
esac

case "$MODE" in
    status)
        show_status
        ;;
    apply|boot-apply)
        preflight_mount || exit 1
        lock_mutation || exit 1
        if [ "$MODE" = boot-apply ] &&
            { [ ! -L "$HOOK" ] || [ "$(readlink "$HOOK")" != "$HOOK_SRC" ]; }; then
            echo "boot: hook no longer installed; skipping"
            exit 0
        fi
        [ -f "$SRC/appinfo.json" ] || { failed "screensaver source check"; exit 1; }
        [ -x "$HOOK_SRC" ] || { failed "hook source check ($HOOK_SRC missing or non-executable)"; exit 1; }
        check_hook || { failed "hook ownership check"; exit 1; }
        inspect_mount || { failed "mount ownership check"; exit 1; }
        python3 "$WATCHER" start "$ASSETS_DIR" || { failed "uninstall watcher startup"; exit 1; }
        if [ "$#" -eq 2 ]; then
            set_timer "$2" || { failed "setting screenSaverTimer"; exit 1; }
        fi
        mount_target || { failed "mount"; exit 1; }
        wait_sam || { failed "SAM readiness"; exit 1; }
        reread_sam web || { failed "SAM reread"; exit 1; }
        set_enabled on || { failed "setting screenSaverEnabled on"; exit 1; }
        install_hook || { failed "hook installation"; exit 1; }
        python3 "$WATCHER" start "$ASSETS_DIR" || { failed "uninstall watcher confirmation"; exit 1; }
        echo "sam_type: $(app_type)"
        ;;
    revert|uninstall-revert)
        preflight_mount || exit 1
        if [ "$MODE" = uninstall-revert ]; then
            # The watcher holds the lifecycle lock throughout this invocation.
            if [ -e "$(dirname "$ASSETS_DIR")" ] || [ -L "$(dirname "$ASSETS_DIR")" ]; then
                echo "uninstall: app is present; refusing cleanup" >&2
                exit 1
            fi
        else
            lock_mutation || exit 1
        fi
        revert_failed=0
        mount_removed=0
        if inspect_mount; then
            if [ "$MOUNT_STATE" = none ]; then
                echo "not mounted"
                mount_removed=1
            elif umount -l "$APP_DIR"; then
                if inspect_mount && [ "$MOUNT_STATE" = none ]; then
                    echo "unmounted $APP_DIR"
                    mount_removed=1
                else
                    echo "unmount: target still mounted or could not be verified" >&2
                    revert_failed=1
                fi
            else
                echo "unmount: failed for $APP_DIR" >&2
                revert_failed=1
            fi
        else
            revert_failed=1
        fi
        if ! remove_hook; then
            echo "revert: hook removal failed" >&2
            revert_failed=1
        fi
        if [ "$mount_removed" = 1 ]; then
            if ! wait_sam; then
                echo "revert: SAM readiness failed" >&2
                revert_failed=1
            elif ! reread_sam flutter; then
                echo "revert: SAM reread failed" >&2
                revert_failed=1
            fi
        else
            echo "revert: SAM reread skipped because the stock mount could not be confirmed" >&2
        fi
        if ! set_enabled off; then
            echo "revert: setting screenSaverEnabled off failed" >&2
            revert_failed=1
        fi
        if [ "$revert_failed" = 1 ]; then
            failed "cleanup" || exit 1
        fi
        if [ "$MODE" = revert ]; then
            python3 "$WATCHER" stop "$ASSETS_DIR" || { failed "uninstall watcher shutdown"; exit 1; }
        fi
        echo "sam_type: $(app_type)"
        ;;
    *)
        usage
        ;;
esac
