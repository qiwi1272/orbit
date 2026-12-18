#!/bin/sh
# Optional Linux status line. Suppress bursts for one minute after a usable
# quota report. An identity-only heartbeat does not start the gate.
stamp="$HOME/.orbit-agy/status.tick"
cached="$HOME/.orbit-agy/status.line"
if [ -r "$stamp" ] && [ -r /proc/uptime ] &&
    read -r owner last < "$stamp" && [ "$owner" = "$PPID" ] &&
    read -r uptime unused < /proc/uptime; then
    now=${uptime%%.*}
    case "$last" in
        ''|*[!0-9]*) ;;
        *) if [ "$now" -ge "$last" ] && [ "$((now - last))" -lt 60 ]; then
               /bin/cat >/dev/null
               if [ -r "$cached" ] && IFS= read -r line < "$cached" && [ -n "$line" ]; then
                   printf '%s
' "$line"
               else
                   printf '%s
' 'Orbit | Cached'
               fi
               exit 0
           fi ;;
    esac
fi
exec "$1" -I -S "$2" --gate
