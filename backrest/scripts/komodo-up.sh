#!/usr/bin/env bash
# Komodo 2.4 passes [[COMPOSE_COMMAND]] as argv. Match the project to the
# deployed directory before allowing config or a full deploy.
set -euo pipefail

project=${PWD##*/}
files=(compose.yaml)
required=(.env)
case $project in
    backrest) files+=(compose.override.yaml); required+=(scripts/up.sh) ;;
    beszel) files+=(compose.override.yaml) ;;
    miniflux|rtorrent) ;;
    *) echo 'Unexpected Komodo stack directory.' >&2; exit 1 ;;
esac
compose=(docker compose -p "$project")
for file in "${files[@]}"; do
    compose+=(-f "$file")
done

check_command() {
    local word
    for word in "${compose[@]}" --env-file .env; do
        [[ ${1-} == "$word" ]] || return 1
        shift
    done
    [[ ( $# == 1 && $1 == config ) || ( $# == 2 && $1 == up && $2 == -d ) ]]
}

if ! check_command "$@"; then
    echo "Expected Komodo config or a full $project deploy without extra arguments." >&2
    exit 1
fi
for file in "${files[@]}" "${required[@]}"; do
    if [[ ! -f $file || ! -s $file || -L $file ]]; then
        echo "Check the deployed $project file: $file" >&2
        exit 1
    fi
done

# Core stores config output. Keep references to secrets unresolved.
if [[ ${!#} == config ]]; then
    exec "$@" --no-interpolate --no-env-resolution
fi

export COMPOSE_REMOVE_ORPHANS=0
if [[ $project != backrest ]]; then
    # Never restart a Quiesce target while Backrest has stopped it. This
    # checks the current state only. Schedule deploys outside the backup window.
    if ! status=$(docker exec quiesce /quiesce status --socket /run/quiesce/control.sock --json) ||
        [[ $status != '{"phase":"idle"}' ]]; then
        echo "Cannot confirm Quiesce is idle. Refusing to deploy $project." >&2
        exit 1
    fi
    exec "$@"
fi

# up.sh makes several Compose calls. Keep all of them on the same project
# and files as the config step, regardless of inherited Compose defaults.
export COMPOSE_PROJECT_NAME=backrest COMPOSE_FILE=compose.yaml:compose.override.yaml
export COMPOSE_PATH_SEPARATOR=: COMPOSE_ENV_FILES=.env COMPOSE_DISABLE_ENV_FILE=0
exec bash scripts/up.sh --wait
