#!/usr/bin/env bash
# Run in the deployed stack directory via make up.backrest or update.backrest.
set -euo pipefail

fail() {
    echo "$*" >&2
    exit 1
}

check_idle() {
    local status
    status=$(docker compose exec -T quiesce /quiesce status --socket /run/quiesce/control.sock --json)
    [[ $status == '{"phase":"idle"}' ]] || fail 'Quiesce is busy. Check backup recovery before upgrading.'
}

# A restart can load a different plan without changing the container ID.
daemon_start() {
    local start
    start=$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$1") || fail 'Cannot inspect Quiesce start.'
    [[ $start == ?*\ ?* ]] || fail 'Missing Quiesce start.'
    echo "$start"
}

plan_digest() {
    [[ -f quiesce.yaml && -s quiesce.yaml && ! -L quiesce.yaml ]] || fail 'Check the deployed quiesce.yaml.'
    sha256sum quiesce.yaml
}

# Inspect the actual mounts, including stopped containers from interrupted
# upgrades. A failed inspection must never be treated as a first install.
describe() {
    local info
    if [[ -n $1 ]]; then
        info=$(docker inspect -f '{{.State.Status}} {{range .Mounts}}{{.Destination}} {{end}}' "$1") || return 1
        case $info in
            running\ *|exited\ *|created\ *) echo "$info" ;;
            *) fail "Unexpected container state for $1. Check recovery before upgrading." ;;
        esac
    fi
}

# Docker can read a stopped container's mounts too. List the archive without
# extracting private tickets. Docker omits Unix sockets (including the old
# control.sock). Accept only the directory header, regardless of tar's suffix.
check_empty() {
    local entries root=${2##*/}
    entries=$(docker cp "$1:$2" - | tar -tf -) || fail "Cannot inspect $3."
    case ${entries%/} in
        .|"$root"|"./$root") ;;
        *) fail "Check the outstanding $3 before upgrading." ;;
    esac
}

check_previous() {
    if [[ $guard_info == *' /run/backup-control '* && $guard_info != *quiesce* ]]; then
        # The former Python guard has a stop list and no Quiesce executable.
        check_empty "$guard" /run/backup-control 'Python guard journal'
    elif [[ $guard_info == running\ * ]]; then
        check_idle
    fi
    if [[ $owner_info == *' /var/lib/backup-hooks '* ]]; then
        check_empty "$owner" /var/lib/backup-hooks 'Quiesce ticket'
    elif [[ $owner_info == *' /run/backup-control '* ]]; then
        check_empty "$owner" /run/backup-control 'Python guard journal'
    elif [[ $owner_info == *quiesce* || ( $owner_info == running\ * && -n $guard ) ]]; then
        fail 'Missing Quiesce ticket mount. Check the existing stack before upgrading.'
    fi
    # Standalone Backrest has no hook mounts. During a retry it may already
    # be stopped with the new daemon running.
}

# Keep the two Compose calls separate even if a service precedes its flags.
service=
flags=()
for arg in "$@"; do
    case $arg in
        --no-deps) ;; # Always supplied below.
        --wait|--force-recreate) flags+=("$arg") ;;
        backrest|quiesce)
            [[ -z $service ]] || fail 'Specify at most one Backrest service.'
            service=$arg ;;
        *) fail "Unsupported Backrest argument: $arg" ;;
    esac
done

# Keep a second deploy from replacing the daemon between the image ID check
# and client installation. The existing stack directory survives rsync.
exec 9<.
flock -n 9 || fail 'Cannot lock the Backrest stack for upgrade.'

# A service rename leaves the old container in the same project. Even a
# stopped orphan can later restart against the same journal and socket.
services=$(docker compose ps --all --orphans --format '{{.Service}}') ||
    fail 'Cannot list existing Backrest services.'
while IFS= read -r existing; do
    [[ $existing != backup-guard ]] ||
        fail 'Found backup-guard in this project. Check recovery and retire the old service before starting Quiesce.'
done <<<"$services"

# Stage the binary before disturbing either service. Never execute it on the
# host. Match the actual daemon by immutable image ID in case the tag moved.
plan=$(plan_digest)
mkdir -p bin
tmp=$(mktemp bin/.quiesce.XXXXXXXX)
source_id=
stamp_tmp=
trap 'rm -f -- "$tmp" "$stamp_tmp"; if [[ -n $source_id ]]; then docker rm "$source_id" >/dev/null; fi' EXIT
image=$(docker compose config --images quiesce)
source_id=$(docker create --network none "$image")
expected=$(docker inspect -f '{{.Image}}' "$source_id")
docker cp "$source_id:/quiesce" "$tmp" || fail 'Cannot copy Quiesce client.'
[[ -n $expected && -s $tmp && -f $tmp && ! -L $tmp ]] || fail 'Invalid Quiesce client.'
chmod 0755 "$tmp"

guard=$(docker compose ps -q --all quiesce)
owner=$(docker compose ps -q --all backrest)
guard_info=$(describe "$guard")
owner_info=$(describe "$owner")
check_previous
if [[ $service == quiesce && -n $owner && $owner_info != *' /var/lib/backup-hooks '* ]]; then
    fail 'Run a full make up.backrest to migrate the old Backrest stack.'
fi
if [[ $owner_info != *' /var/lib/backup-hooks '* ]]; then
    # Compose down leaves named volumes behind. Check the target volume
    # even when there is no previous Backrest container to inspect.
    tickets=$(docker compose run --rm --no-deps -T --entrypoint ls backrest -A /var/lib/backup-hooks) ||
        fail 'Cannot inspect the Quiesce ticket volume.'
    [[ -z $tickets ]] || fail 'Check the outstanding Quiesce ticket before upgrading.'
fi

# The Compose hash covers only the bind path. Even docker cp can see
# a newer inode than the one the daemon read. Trust only a plan recorded
# for this exact start. On the first update there is no record yet.
stamp=bin/.quiesce.plan
recreate=()
if [[ -n $guard ]]; then
    previous=$(daemon_start "$guard")
    if [[ ! -f $stamp || -L $stamp ]] || ! printf '%s\n' "$previous $plan" | cmp -s - "$stamp"; then
        recreate=(--force-recreate)
    fi
fi
if [[ $service == quiesce && ${flags[*]} == *--force-recreate* ]]; then
    recreate=(--force-recreate)
fi
if [[ $owner_info == running\ * ]]; then
    # Docker needs the PID column to select processes inside this container.
    processes=$(docker top "$owner" -eo pid,comm)
    [[ $processes != *restic* ]] || fail 'Backrest is busy. Wait for restic to finish.'
    # Keep the scheduler stopped across any failure, including a lost SSH
    # connection. Check again in case a hook started during the preflight.
    docker compose stop backrest
    [[ $(describe "$owner") == exited\ * ]] || fail 'Backrest did not stop.'
    check_previous
fi

docker compose up -d --wait --no-deps "${recreate[@]}" quiesce
# A healthy control socket can report pending work from a previous run.
check_idle
daemon=$(docker compose ps -q --status running quiesce)
actual=$(docker inspect -f '{{.Image}}' "$daemon")
[[ $actual == "$expected" ]] || fail 'Quiesce image changed. Retry with Backrest stopped.'
current=$(daemon_start "$daemon")
if (( ${#recreate[@]} )) && [[ $daemon == "$guard" ]]; then
    fail 'Quiesce was not recreated. Retry with Backrest stopped.'
fi
after=$(plan_digest)
[[ $after == "$plan" ]] || fail 'Quiesce plan changed during startup. Retry with Backrest stopped.'
if [[ ! -x bin/quiesce ]] || ! cmp -s "$tmp" bin/quiesce; then
    mv -fT -- "$tmp" bin/quiesce
fi
stamp_tmp=$(mktemp bin/.quiesce.XXXXXXXX)
printf '%s\n' "$current $plan" > "$stamp_tmp"
mv -fT -- "$stamp_tmp" "$stamp"
if [[ $service != quiesce ]]; then
    docker compose up -d --no-deps "${flags[@]}" backrest
elif [[ $owner_info == running\ * ]]; then
    # A plan-only change recreates just the daemon.
    docker compose up -d --wait --no-deps --no-recreate backrest
fi
