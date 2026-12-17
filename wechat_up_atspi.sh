#!/bin/bash
# 启动一个带 AT-SPI 的微信（WSL 侧）。
#
# AT-SPI 树只有在微信进程与 at-spi-bus-launcher 共用同一个持久 session bus
# 时才完整；`dbus-run-session` 的临时 bus 会让树只剩导航栏。
set -u

RUNTIME="${WLC_WX_RUNTIME:-/tmp/wechat-linux-channel-runtime}"
BUS="unix:path=$RUNTIME/bus"
mkdir -p "$RUNTIME"; chmod 700 "$RUNTIME"

export XDG_RUNTIME_DIR="$RUNTIME"
export DISPLAY="${WLC_DISPLAY:-${WECHAT_DISPLAY:-:99}}"
export QT_QPA_PLATFORM=xcb
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
export QT_ACCESSIBILITY=1
export NO_AT_BRIDGE=0
export XDG_SESSION_TYPE=x11
export XDG_CURRENT_DESKTOP=GNOME
export LIBGL_ALWAYS_SOFTWARE=1

# 1) 持久 session bus（不是 dbus-run-session 的临时 bus）
export DBUS_SESSION_BUS_ADDRESS="$BUS"
if ! dbus-send --session --print-reply --dest=org.freedesktop.DBus \
     / org.freedesktop.DBus.Peer.Ping >/dev/null 2>&1; then
    rm -f "$RUNTIME/bus"
    dbus-daemon --session --address="$BUS" --fork \
        --print-pid >"$RUNTIME/bus.pid" 2>/dev/null
    sleep 0.5
fi

# 2) AT-SPI 总线；地址落盘给 bridge/后续进程
if ! dbus-send --session --print-reply --dest=org.freedesktop.DBus / \
       org.freedesktop.DBus.ListNames 2>/dev/null | grep -q 'org.a11y.Bus'; then
    /usr/libexec/at-spi-bus-launcher >/tmp/atspi-bus.log 2>&1 &
    sleep 1.5
fi
A11Y=$(dbus-send --session --dest=org.a11y.Bus --print-reply \
       /org/a11y/bus org.a11y.Bus.GetAddress 2>/dev/null \
       | grep string | sed 's/.*"\(.*\)"/\1/')
export AT_SPI_BUS_ADDRESS="$A11Y"
printf '%s' "$BUS" >/tmp/wx_dbus_addr
printf '%s' "$A11Y" >/tmp/wx_atspi_addr

# 3) 启动微信；exec 保持 PID/日志由调用方管理
exec "${WLC_WECHAT_BIN:-/opt/wechat/wechat}" --no-sandbox
