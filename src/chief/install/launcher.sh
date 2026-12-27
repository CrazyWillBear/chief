cd "$REPO_DIR"
CMD="${1:-help}"
case "$CMD" in
  run)
    exec "$UV_BIN" run --frozen python -m chief.entrypoint
    ;;
  start|stop|status|update|check-updates|release|wizard|uninstall|compact|account|squad|session)
    shift
    exec "$UV_BIN" run --frozen python -m chief.install "$CMD" "$@"
    ;;
  help|-h|--help)
    cat <<'USAGE'
chief — personal AI agent
  chief run        run the daemon in the foreground
  chief start      start the daemon (autostart service)
  chief stop       stop the daemon
  chief status     service + web UI state
  chief update     switch to the newest release (reverts if it fails to boot)
  chief check-updates  is a newer core release out? (no changes)
  chief release <major|minor|patch>  cut a release (upstream repo only)
  chief wizard     re-run the first-run wizard (password / key / budget cap)
  chief account    give chief its own system user (interactive only)
  chief compact <thread> [focus]  force-compact a thread's history now (via the
                          daemon), optionally steering what the note keeps
  chief squad ...  manage squads, as /squad in chat (e.g. squad list --json)
  chief session ...  manage web sessions, as /session in chat (list, new, delete)
  chief uninstall  remove service + launcher (--purge-data removes data too)
USAGE
    ;;
  *)
    echo "unknown command: $CMD (try: chief help)" >&2
    exit 2
    ;;
esac
