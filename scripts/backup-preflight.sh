#!/usr/bin/env bash
# Read-only host checks sent over SSH by backup_preflight.py.
set -euo pipefail

fail() {
    echo "Backrest preflight: $*" >&2
    exit 1
}

[[ $# == 0 || ( $# == 1 && $1 == --require-auth ) ]] || fail 'Unexpected arguments.'
# Reserve SSH stdin for the API call, including an empty header on first setup.
exec 8<&0 </dev/null
exec 9<.
flock -n 9 || fail 'An upgrade is in progress.'

owner=$(docker compose ps -q --all backrest)
guard=$(docker compose ps -q --all quiesce)
[[ $owner =~ ^[0-9a-f]{64}$ && $guard =~ ^[0-9a-f]{64}$ && $owner != "$guard" ]] ||
    fail 'Expected one existing Backrest and Quiesce pair.'

check_container() {
    local service=$1 id=$2 meta image state health project name container directory
    meta=$(docker inspect -f '{{.State.Status}} {{.State.Health.Status}} {{.Config.Image}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Name}} {{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$id")
    read -r state health image project name container directory <<< "$meta"
    # The Compose file fixes both container names. A second project run
    # from the same directory must not vouch for the production pair.
    [[ $state == running && $health == healthy && $name == "$service" &&
        $container == "/$service" && $directory == "$PWD" &&
        $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail "Check $service health and Compose ownership."
    [[ $project == "$stack" ]] || fail 'The containers belong to different projects.'
    [[ ${image##*:} =~ ^[[:alnum:]_.-]+$ ]] || fail "Check $service image."
    printf '%s %s healthy\n' "$service" "${image##*:}"
}

# Verify the original recovery volumes before trusting an empty ticket
# directory or an idle response from a daemon with a different journal.
check_mounts() {
    local mounts
    mounts=$(docker inspect -f '{{range .Mounts}}{{println .Destination .Type .Name .RW}}{{end}}' "$owner")
    if ! grep -Fxq "/run/quiesce volume ${stack}_quiesce-control false" <<< "$mounts" ||
       ! grep -Fxq "/var/lib/backup-hooks volume ${stack}_quiesce-tickets true" <<< "$mounts"; then
        fail 'Check Backrest control and ticket mounts.'
    fi
    mounts=$(docker inspect -f '{{range .Mounts}}{{println .Destination .Type .Name .RW}}{{end}}' "$guard")
    if ! grep -Fxq "/run/quiesce volume ${stack}_quiesce-control true" <<< "$mounts" ||
       ! grep -Fxq "/var/lib/quiesce volume ${stack}_quiesce-state true" <<< "$mounts"; then
        fail 'Check Quiesce control and journal mounts.'
    fi
}

binary_hash() {
    docker cp "$1" - | tar -xO | sha256sum
}

check_client() {
    local daemon client installed
    [[ -s bin/quiesce && -x bin/quiesce && -f bin/quiesce && ! -L bin/quiesce && ! -L bin ]] ||
        fail 'Check the installed Quiesce client.'
    # The daemon image is built FROM scratch. Hash both mounted views on
    # the caller, without a shell in Quiesce or a temporary container.
    daemon=$(binary_hash "$guard:/quiesce")
    client=$(binary_hash "$owner:/opt/quiesce/quiesce")
    installed=$(sha256sum < bin/quiesce)
    [[ -n $daemon && $daemon == "$client" && $client == "$installed" ]] ||
        fail 'The Quiesce daemon and installed client differ.'
}

check_idle() {
    local status entries processes
    status=$(docker exec "$guard" /quiesce status --socket /run/quiesce/control.sock --json)
    [[ $status == '{"phase":"idle"}' ]] || fail 'Quiesce is busy or recovery is pending.'
    entries=$(docker exec "$owner" ls -A /var/lib/backup-hooks | wc -c)
    (( entries == 0 )) || fail 'Outstanding Quiesce ticket. Check recovery.'
    processes=$(docker top "$owner" -eo pid,comm)
    [[ $processes == *backrest* && $processes != *restic* && $processes != *quiesce* ]] ||
        fail 'Check running Backrest, restic and hook processes.'
}

stack=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$owner")
check_container backrest "$owner"
check_container quiesce "$guard"
check_mounts
check_client
check_idle

# A server with auth disabled also accepts requests with a Basic header.
# Make sure anonymous access is denied before sending the credentials.
if [[ ${1:-} == --require-auth ]]; then
    status=$(docker exec "$owner" curl -q --noproxy '*' -sS --max-time 10 \
        -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' --data '{}' \
        http://127.0.0.1:9898/v1.Backrest/GetConfig) ||
        fail 'Cannot verify Backrest authentication.'
    [[ $status == 401 ]] || fail 'Expected HTTP 401 for anonymous Backrest access.'
fi

# Read the full queue while holding the same lock. A lastN filter can hide
# a long-running job behind more recent operations. Finish with the Docker
# host's time and a delimiter so a truncated clock cannot pass the check.
printf '\0'
docker exec -i "$owner" curl -q --noproxy '*' -fsS --max-time 20 --header @- \
    -H 'Content-Type: application/json' --data '{"selector":{}}' \
    http://127.0.0.1:9898/v1.Backrest/GetOperations <&8 || {
    code=$?
    if [[ ${1:-} == --require-auth ]]; then
        echo 'Backrest preflight: Cannot read the operation queue. Check the Backrest admin password and local API.' >&2
    fi
    exit "$code"
}
now=$(date +%s%3N)
printf '\0%s\0' "$now"
