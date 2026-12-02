#!/usr/bin/env bash

set -Eeuo pipefail

wait_for_host=false
if [[ ${1:-} == --wait ]]; then
  wait_for_host=true
  shift
fi
lock_path=/run/lock/amd-ci-gpu.lock
if [[ ${1:-} == --lock-path ]]; then
  [[ $# -eq 2 ]] || {
    echo "ERROR: --lock-path requires exactly one path" >&2
    exit 2
  }
  lock_path=$2
elif [[ $# -ne 0 ]]; then
  echo "usage: $0 [--wait] [--lock-path PATH]" >&2
  exit 2
fi

exec 8>>"${lock_path}.gate"
exec 9>>"${lock_path}"
while ! flock -n 8 || ! flock -n 9; do
  if ! ${wait_for_host}; then
    echo busy
    exit 75
  fi
  # Timeout keeps waiting; EOF means the coordinator no longer owns this request.
  if read -r -t 1; then exit 1; else status=$?; fi
  (( status > 128 )) || exit 1
done

if compgen -G "${lock_path}.claims/*.claim" >/dev/null; then
  echo quarantined
  exit 1
fi
echo acquired

# The coordinator keeps this SSH stream open for the lifetime of its Buildkite
# bootstrap. EOF, cancellation, or a broken connection releases fd 9.
cat >/dev/null
