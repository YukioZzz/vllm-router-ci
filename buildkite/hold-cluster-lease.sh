#!/usr/bin/env bash

set -Eeuo pipefail

readonly LOCK_PATH=/run/lock/amd-ci-gpu.lock
readonly WORKER_SSH_HOST=vllm-router-rocm-worker
readonly REMOTE_HOLDER_PATH=/usr/local/sbin/amd-ci-hold-remote-lease
readonly RETRY_SECONDS=10

if [[ $# -lt 3 || $# -gt 4 ]]; then
  echo "usage: $0 OWNER_PID OWNER_STARTTIME READY_PATH [1|2]" >&2
  exit 2
fi

readonly OWNER_PID=$1
readonly OWNER_STARTTIME=$2
readonly READY_PATH=$3
readonly NODES=${4-2}
case "${NODES}" in
  1|2) ;;
  *) echo "ERROR: node count must be 1 or 2" >&2; exit 2 ;;
esac

[[ ${OWNER_PID} =~ ^[1-9][0-9]*$ ]] || exit 2
[[ ${OWNER_STARTTIME} =~ ^[1-9][0-9]*$ ]] || exit 2

remote_pid=
remote_read_fd=
remote_write_fd=

process_matches() {
  local stat_line stat_tail
  local -a fields

  [[ -r /proc/${OWNER_PID}/stat ]] || return 1
  stat_line=$(<"/proc/${OWNER_PID}/stat")
  stat_tail=${stat_line##*) }
  read -r -a fields <<<"${stat_tail}"
  [[ ${#fields[@]} -ge 20 && ${fields[0]} != Z && ${fields[19]} == "${OWNER_STARTTIME}" ]]
}

write_status() {
  local status=$1
  local temporary_path="${READY_PATH}.tmp.$$"

  printf '%s\n' "${status}" >"${temporary_path}"
  mv -f "${temporary_path}" "${READY_PATH}"
}

cleanup_remote() {
  if [[ -n ${remote_write_fd} ]]; then
    eval "exec ${remote_write_fd}>&-" 2>/dev/null || true
    remote_write_fd=
  fi
  if [[ -n ${remote_read_fd} ]]; then
    eval "exec ${remote_read_fd}<&-" 2>/dev/null || true
    remote_read_fd=
  fi
  if [[ -n ${remote_pid} ]]; then
    kill "${remote_pid}" 2>/dev/null || true
    wait "${remote_pid}" 2>/dev/null || true
    remote_pid=
  fi
}

cleanup() {
  cleanup_remote
}
trap cleanup EXIT
trap 'exit 130' TERM INT HUP

process_matches || {
  write_status owner-gone
  exit 1
}

if ! { exec 8<"${LOCK_PATH}.gate"; } || ! { exec 9<"${LOCK_PATH}"; }; then
  write_status lock-unavailable
  exit 1
fi

while process_matches; do
  if ! flock -n 8 || ! flock -n 9; then
    sleep "${RETRY_SECONDS}" 8>&- 9>&-
    continue
  fi
  if compgen -G "${LOCK_PATH}.claims/*.claim" >/dev/null; then
    write_status quarantined
    exit 1
  fi

  if [[ ${NODES} == 1 ]]; then
    process_matches || { write_status owner-gone; exit 1; }
    write_status acquired
    while process_matches; do sleep 2 8>&- 9>&-; done
    exit 0
  fi

  coproc REMOTE_LEASE {
    ssh -T -o BatchMode=yes -o ConnectTimeout=10 \
      -o ServerAliveInterval=5 -o ServerAliveCountMax=2 \
      "${WORKER_SSH_HOST}" "${REMOTE_HOLDER_PATH} --wait"
  }
  remote_read_fd=${REMOTE_LEASE[0]}
  remote_write_fd=${REMOTE_LEASE[1]}
  remote_pid=${REMOTE_LEASE_PID}

  remote_status=
  while process_matches && kill -0 "${remote_pid}" 2>/dev/null; do
    if IFS= read -r -t 1 -u "${remote_read_fd}" remote_status; then break; fi
    [[ -z ${remote_status} ]] || break
  done
  if [[ ${remote_status} == acquired ]]; then
    process_matches || {
      write_status owner-gone
      exit 1
    }
    write_status acquired
    while process_matches; do
      if ! kill -0 "${remote_pid}" 2>/dev/null; then
        wait "${remote_pid}" 2>/dev/null || true
        remote_pid=
        write_status lease-lost
        # Losing the worker lock while a two-node job is active is unsafe.
        # Terminating the bootstrap lets Buildkite clean up the job rather than
        # continuing after another owner can claim the worker.
        kill -TERM "${OWNER_PID}" 2>/dev/null || true
        exit 1
      fi
      sleep 2 8>&- 9>&-
    done
    exit 0
  fi

  cleanup_remote
  if [[ ${remote_status} == quarantined ]]; then
    write_status worker-quarantined
    exit 1
  fi
  flock -u 9
  flock -u 8
  sleep "${RETRY_SECONDS}" 8>&- 9>&-
done

write_status owner-gone
exit 1
