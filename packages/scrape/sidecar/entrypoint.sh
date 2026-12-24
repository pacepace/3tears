#!/usr/bin/env bash
set -euo pipefail

# Xvfb startup discipline mirrors Pace's 14-eng-playwright-headed reference
# repo: poll for the X11 socket file directly, and clean up stale lock files
# from a previous run before and after. The socket is the X SERVER's own
# readiness signal and needs no tooling to observe, which is why this loop
# asks the filesystem.
#
# The window-manager check further down does use x11-utils (`xprop`), because
# "is a WM managing this display" is an EWMH property on the root window and
# there is no filesystem equivalent to poll. Different question, different
# mechanism; this one deliberately stays dependency-free.

DISPLAY_NUM="${THREETEARS_SCRAPE_SIDECAR_DISPLAY_NUM:-99}"
SCREEN_GEOM="${THREETEARS_SCRAPE_SIDECAR_SCREEN_GEOM:-1920x1080x24}"
PORT="${THREETEARS_SCRAPE_SIDECAR_PORT:-8088}"

export DISPLAY=":${DISPLAY_NUM}"

cleanup() {
    echo "[entrypoint] cleaning up"
    pkill -P $$ || true
    rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" || true
}
trap cleanup EXIT INT TERM

rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" || true

echo "[entrypoint] starting Xvfb on ${DISPLAY} ${SCREEN_GEOM}"
Xvfb "${DISPLAY}" -screen 0 "${SCREEN_GEOM}" -nolisten tcp -ac &

for _ in $(seq 1 100); do
    if [ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; then
        break
    fi
    sleep 0.1
done
[ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ] || { echo "[entrypoint] Xvfb failed to start"; exit 1; }

# A window manager, without which this display cannot be operated by a human. Bare Xvfb maps
# windows in creation order with no title bars, no alt-tab and no click-to-focus, so a session
# holding several targets stacks them and only the last one opened is reachable. That makes the
# bounded working set undeliverable: three of four slots would hold targets nobody can get to.
#
# Started at boot rather than with the VNC, unlike x11vnc. That is an exposure surface and
# stays down until someone arrives; a window manager is not reachable from outside
# and costs a few megabytes of RSS, and starting it on demand would mean restacking windows
# that already exist -- openbox adopts what is mapped when it starts, but Chromium has already
# chosen its geometry by then.
# `openbox-session` rather than `openbox`, because it runs the autostart file and plain openbox
# does not. Everything the desktop needs -- the DPI that THREETEARS_SCRAPE_SIDECAR_UI_SCALE turns into Xft.dpi, and the
# taskbar -- lives there instead of here.
#
# That placement is the fix, not a preference. Doing it in this script means racing Xvfb: the
# socket path appears before the server accepts connections, and an `xrdb` that loses that race
# reports success having set nothing, so the log claimed a DPI that `xrdb -query` could not
# find. Autostart runs after the window manager has connected, which is proof the server is
# ready rather than a guess about when it will be.
#
# `cleanup` reaps it: `pkill -P $$` takes every direct child.
echo "[entrypoint] starting openbox-session on ${DISPLAY}"
openbox-session &

# Waited for, the same way Xvfb above is. `set -e` does not see a backgrounded child fail, so
# without this the window manager is the one boot step whose failure is detected by an operator
# arriving to find the display unusable -- no taskbar, no way to switch between targets, and
# the DPI scaling in the autostart file never applied either, since tint2 and Xft.dpi both hang
# off this process.
#
# `_NET_SUPPORTING_WM_CHECK` is the EWMH property a compliant window manager sets on the root
# window once it is managing the display. Polling it asks the question that matters -- is a WM
# actually running -- rather than whether a process was spawned.
#
# The answer is read whole and then matched, never piped into `grep -q`: under `pipefail` that pipeline fails when grep
# exits on its first match while xprop is still writing (xprop dies of SIGPIPE, 141), so a running window manager
# read as missing and the boot was refused.
wm_running() {
    local out
    out="$(xprop -root _NET_SUPPORTING_WM_CHECK 2>/dev/null)" || return 1
    [[ "$out" == *"window id"* ]]
}
for _ in $(seq 1 100); do
    if wm_running; then
        break
    fi
    sleep 0.1
done
wm_running || {
    echo "[entrypoint] openbox-session failed to start; the display would be unusable by a human"
    exit 1
}

# THREETEARS_SCRAPE_SIDECAR_BIND_HOST decides who can reach 8088, and it defaults to LOOPBACK.
#
# This port mints session tokens and returns raw cookie jars from a human's solved
# session, and it authenticates nobody by design -- deciding who should hold a token
# happens where identity lives. Until 2026-08-18 it bound 0.0.0.0 unconditionally, so
# "anything sharing this network is trusted" was an assumption nothing stated and
# nothing enforced (SCR-1FK5 point 3).
#
# The default is now the safe one. On Kubernetes -- the shipping shape since SCR-7VD2 --
# the front-door container shares the pod's network namespace, so loopback is exactly
# right and nothing else can reach the port at all.
#
# Under docker compose each container has its OWN namespace, so loopback would make the
# port unreachable even through a published port. A compose deployment must therefore
# widen this deliberately, which is the point: the assumption becomes stated rather than
# inherited. See `docker-compose.yml`, which sets it and says why.
BIND_HOST="${THREETEARS_SCRAPE_SIDECAR_BIND_HOST:-127.0.0.1}"

echo "[entrypoint] starting nodriver sidecar on ${BIND_HOST}:${PORT}"
exec uvicorn main:app --host "${BIND_HOST}" --port "${PORT}"
