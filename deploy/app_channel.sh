# Hold the collector lock through selection, AP setup and UI startup.
if [[ $# == 0 ]]; then
  "$python" -u startup_connection.py >>logs/ui.log 2>&1 || exit 1
  set -- --connection-prepared
fi
