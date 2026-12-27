# shellcheck shell=sh
# Body of an installed continuity launcher. The installed file sets `python`, `infra` (this folder),
# `config` and `cache`, then sources this file, so its own arguments and stdin arrive here:
#
#   #!/bin/sh
#   python=/path/to/python3 infra=/path/to/core/infra config=/path/to/config.json cache=/path/to/pycache
#   . "$infra/continuity-launcher.sh"
#
# Compiled bytecode goes to `cache`: the implementation folder may be a read-only release.
: "${python:?}" "${infra:?}" "${config:?}" "${cache:?}"
unset PYTHONDONTWRITEBYTECODE
export PYTHONPYCACHEPREFIX="$cache"

# Claude waits for this hook after every shell command, and starting the interpreter and reading the
# state file costs a noticeable part of a second. For a shell command that event never recorded which
# files changed; it refreshed last_seen_at and turn_state, registered the session when its folder had
# moved to another checkout, and added a diagnostic row. The next prompt, edit or Stop does the same,
# so the event ends here. A payload whose fields come in another order just takes the full path.
if [ "${1-}" = hook ]; then
  payload=$(cat)
  case "$*:$payload" in
    "hook --runtime claude:"*'"hook_event_name":"PostToolUse","tool_name":"Bash"'*) exit 0 ;;
  esac
  exec "$python" "$infra/continuity.py" --config "$config" "$@" <<EOF
$payload
EOF
fi
exec "$python" "$infra/continuity.py" --config "$config" "$@"
