#!/bin/sh
# Commands:  run (default) | login | bot | status | progress | sessions | session <id> | resume <id> | spool | clean-spool [--older-than DAYS] [--yes] | check | init | chats | topics <chat> | menu | any other command
set -e
mkdir -p resources sessions media

cmd="${1:-run}"
[ "$#" -gt 0 ] && shift

case "$cmd" in
  run)    exec python /app/run.py "$@" ;;
  login)  exec python /app/run.py --login "$@" ;;
  bot)    exec python /app/run.py --bot "$@" ;;
  status) exec python /app/run.py --status "$@" ;;
  progress) exec python /app/run.py --progress "$@" ;;
  sessions) exec python /app/run.py --sessions "$@" ;;
  session) exec python /app/run.py --session "$@" ;;
  resume) exec python /app/run.py --resume "$@" ;;
  spool) exec python /app/run.py --spool "$@" ;;
  check) exec python /app/run.py --check "$@" ;;
  clean-spool) exec python /app/run.py --clean-spool "$@" ;;
  chats)  exec python /app/run.py --list-chats "$@" ;;
  topics) exec python /app/run.py --list-topics "$@" ;;
  sync-topics) exec python /app/run.py --sync-topics "$@" ;;
  menu)   exec python /app/main.py "$@" ;;
  init)
    if [ -f resources/rules.json ]; then
      echo "resources/rules.json already exists - not touching it."
    else
      cp /app/rules.example.json resources/rules.json
      echo "Created data/resources/rules.json - edit the chat ids and topic ids, then start the container."
    fi
    ;;
  *)      exec "$cmd" "$@" ;;
esac
