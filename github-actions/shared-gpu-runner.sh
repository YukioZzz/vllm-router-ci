#!/usr/bin/env bash
# Dedicated shared runner service entry point; never run as a workflow step.
set -Eeuo pipefail
[[ $# == 2 && $1 =~ ^[1-9][0-9]*$ ]] || {
  echo 'usage: shared-gpu-runner.sh GPU_COUNT ABSOLUTE_RUNNER_ROOT' >&2
  exit 2
}
[[ $2 == /* && -x $2/bin/Runner.Listener ]]
runner_root=$(realpath -e -- "$2")
legacy_root=$(realpath -m -- /opt/actions-runner/smg)
if [[ ${runner_root} == "${legacy_root}" || ${runner_root} == "${legacy_root}/"* ]]; then
  echo "ERROR: shared admission requires a separate runner root, not the existing SMG runner" >&2
  exit 2
fi
runner_settings=
if [[ -f "${runner_root}/.env" ]]; then
  runner_settings=$(cat -- "${runner_root}/.env")
fi
# The listener also reads .env; legacy job hooks would acquire an exclusive
# host lock inside a shared lease, or run cleanup outside the GPU allocation.
if [[ -n ${ACTIONS_RUNNER_HOOK_JOB_STARTED:-} || -n ${ACTIONS_RUNNER_HOOK_JOB_COMPLETED:-} ]] \
   || grep -Eq '^ACTIONS_RUNNER_(HOOK_JOB_STARTED|HOOK_JOB_COMPLETED|CONTAINER_HOOKS)=' <<<"${runner_settings}"; then
  echo "ERROR: shared runner must not inherit existing job or container hooks" >&2
  exit 2
fi
: "${AMD_CI_DOCKER_HOOK:?pin and install the official Actions Docker hook first}"
[[ -f ${AMD_CI_DOCKER_HOOK} ]]
# Every registration needs a unique name, work root and count-specific label.
# No existing SMG mixed runner registration is reused or modified.
export ACTIONS_RUNNER_CONTAINER_HOOKS=/usr/local/lib/amd-ci/github-actions/gpu-container-hook.js
export ACTIONS_RUNNER_REQUIRE_JOB_CONTAINER=true
cd "${runner_root}"
exec python3 /usr/local/lib/amd-ci/shared/gpu_lease.py \
  --count "$1" --avoid-router-window --idle-seconds 900 \
  -- ./bin/Runner.Listener run --once
