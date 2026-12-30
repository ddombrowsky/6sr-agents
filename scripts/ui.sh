#!/bin/bash
# The web UI (master_agent/web_ui.py), a supervisor program inside this container.
#
#   /opt/ui.sh install    add it to supervisor and start it; from then on it starts with
#                         the container (create.sh does this for a new one)
#   /opt/ui.sh url        print the link to open, which signs the browser in
#   /opt/ui.sh start | stop | restart | status | log
#   /opt/ui.sh new-token  sign every browser out and print a new link
#   /opt/ui.sh serve      run it in the foreground (what supervisor calls)
#
# Restarting the UI does not disturb a cycle or revision that was started from it.

CONF=/etc/supervisor/conf.d/web_ui.conf
TOKEN=/root/.ssr_ui_token
LOG=/var/log/supervisor/web_ui.log
PORT=8600

url() {
    [ -s "$TOKEN" ] || { echo "not started yet: /opt/ui.sh install" >&2 ; exit 1 ; }
    echo "http://$(hostname -i | cut -d' ' -f1):$PORT/?token=$(cat "$TOKEN")"
}

case "$1" in
    install)
        cat > "$CONF" <<CONF_EOF
[program:web_ui]
command=/opt/ui.sh serve
directory=/opt
autostart=true
autorestart=true
startsecs=2
stdout_logfile=$LOG
stdout_logfile_maxbytes=1MB
stdout_logfile_backups=1
redirect_stderr=true
stopsignal=TERM
CONF_EOF
        supervisorctl reread && supervisorctl update web_ui
        for _ in 1 2 3 4 5 6 7 8 9 10 ; do [ -s "$TOKEN" ] && break ; sleep 1 ; done
        url ;;
    url) url ;;
    start|stop|restart|status) supervisorctl "$1" web_ui ;;
    log) tail -n 50 "$LOG" ;;
    new-token) rm -f "$TOKEN" ; supervisorctl restart web_ui ; sleep 2 ; url ;;
    serve)
        cd /opt || exit 1
        . ./env.sh
        export UI_PORT=$PORT UI_TOKEN_FILE=$TOKEN
        exec /opt/agents/venv/bin/python -B -u /opt/master_agent/web_ui.py ;;
    *) sed -n '2,/^$/s/^# \{0,1\}//p' "$0" >&2 ; exit 2 ;;
esac
