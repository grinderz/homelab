#!/usr/bin/env bash
# Called by Komodo in the selected stack directory. GitHub supplies only a tag.
set -euo pipefail
export LC_ALL=C
umask 077

fail() {
    echo "$*" >&2
    exit 1
}

stack=${PWD##*/}
prefix=
services=("$stack")
files=(compose.yaml)
case $stack in
    gatus) images=(twinproduction/gatus); prefix=v ;;
    notify) images=(caronc/apprise) ;;
    cloud-sync) images=(rclone/rclone) ;;
    rtorrent) images=(crazymax/rtorrent-rutorrent) ;;
    beszel)
        services+=(beszel-agent)
        images=(henrygd/beszel henrygd/beszel-agent)
        files+=(compose.override.yaml) ;;
    miniflux)
        services+=(db db-dump)
        images=(miniflux/miniflux postgres postgres) ;;
    *) fail "Unexpected stack directory." ;;
esac
number='(0|[1-9][0-9]*)'
stable="^${prefix}${number}[.]${number}[.]${number}$"
short="^${number}[.]${number}$"
pg_stable="^${number}[.]${number}-alpine$"
pg_floating="^${number}-alpine$"
rt_stable="^${number}[.]${number}[.]${number}-0[.]${number}[.]${number}$"

check_tag() {
    if [[ $stack == rtorrent ]]; then
        [[ $1 =~ $rt_stable && ${#1} -le 128 ]] || fail "Expected a ruTorrent-rTorrent tag (X.Y.Z-0.A.B)."
    elif [[ $image == postgres ]]; then
        [[ $1 =~ $pg_stable && ${#1} -le 128 ]] || fail "Expected a PostgreSQL M.N-alpine tag."
    else
        [[ $1 =~ $stable && ${#1} -le 128 ]] || fail "Expected a stable $stack tag (${prefix}X.Y.Z)."
    fi
}

newest() {
    printf '%s\n' "$1" "$2" | sort -V | tail -n 1
}

at_least() {
    if [[ $stack == rtorrent ]]; then
        # A newer ruTorrent can ship with an older rTorrent, or vice versa.
        # Compare both halves but only ever deploy a complete published tag.
        [[ $(newest "${1%-*}" "${2%-*}") == "${1%-*}" &&
           $(newest "${1#*-}" "${2#*-}") == "${1#*-}" ]]
    else
        [[ $(newest "$1" "$2") == "$1" ]]
    fi
}

# All services in the stack must see the same GitHub revision.
fetch_manifest() {
    local status code=0
    status=$(curl -q --proto '=https' --tlsv1.2 --connect-timeout 4 --max-time 12 --max-filesize 32768 \
        --silent --output "$work/remote" --write-out '%{http_code}' \
        "https://raw.githubusercontent.com/$repo/master/$stack/compose.yaml") || code=$?
    local refused="GitHub request refused (curl $code, HTTP $status)."
    case "$code:$status" in
        0:200) available=true ;;
        0:404)
            # rTorrent may be running before its first manifest reaches master.
            [[ $stack == rtorrent ]] || fail "$refused"
            github_status="missing (404)"
            echo "GitHub rtorrent manifest missing (HTTP 404). Checking the deployed tag." >&2 ;;
        5:*|6:*|7:*|18:*|28:*|52:*|55:*|56:*|92:*|0:408|0:429|0:5??)
            # curl can time out reading the body after receiving a permanent error.
            [[ $status != 4?? || $status == 408 || $status == 429 ]] || fail "$refused"
            echo "GitHub unavailable (curl $code, HTTP $status). Checking the deployed tag." >&2
            return 0 ;;
        *) fail "$refused" ;;
    esac
}

# Read each literal image under its own service. No downloaded Compose
# directives, environment settings or shell fragments reach Docker.
manifest_tag() {
    awk -v service="$1" -v start="    image: $2:" -v expected="${#services[@]}" '
        /^[^[:space:]#]/ { services = ($0 == "services:"); sections += services; active = 0 }
        /^  [^[:space:]#]/ { active = services && $0 == ("  " service ":"); groups += active }
        /^[[:space:]]*image:/ {
            count++
            if (active && index($0, start) == 1) tag = substr($0, length(start) + 1)
        }
        END { if (sections != 1 || groups != 1 || count != expected || tag !~ /^v?[0-9.]+(-alpine|-[0-9.]+)?$/) exit 1; print tag }
    ' || fail "Invalid $service image in $3."
}

repo=${1-}
[[ $repo =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || fail "Invalid GitHub project."
shift
guarded=false
if [[ ${1-} == --quiesce ]]; then
    [[ $stack == beszel || $stack == miniflux || $stack == rtorrent ]] || fail "Unexpected Quiesce target."
    guarded=true
    shift
fi
compose=(docker compose -p "$stack")
for file in "${files[@]}"; do compose+=(-f "$file"); done
preview=false
if [[ $# == 1 && $1 == preview ]]; then
    preview=true
    set -- "${compose[@]}" --env-file .env config
fi
for word in "${compose[@]}" --env-file .env; do
    [[ ${1-} == "$word" ]] || fail "Unexpected $stack project or files."
    shift
done
if [[ ! ( $# == 1 && $1 == config ) &&
      ! ( $# == 2 && $1 == pull && $2 == --ignore-buildable ) &&
      ! ( $# == 2 && $1 == up && $2 == -d ) ]]; then
    fail "Use the full update-$stack procedure."
fi
# Core serializes deployments per Stack. Remember only the selected tag and
# the inputs it belongs to between the three separate Periphery commands.
dir=${PERIPHERY_ROOT_DIRECTORY:?}
[[ -d $dir && $dir == /* && $dir != / ]] || fail "Invalid Periphery workspace."
state="$dir/.$stack-update"
if [[ $1 == config ]] && ! "$preview"; then rm -f -- "$state"; fi
for file in "${files[@]}" .env; do
    [[ -s $file && -f $file && ! -L $file ]] || fail "Check $stack $file."
done
work=$(mktemp -d "$dir/.$stack.XXXXXXXX")
trap 'rm -f -- "$work/remote" "$work/state"; rmdir -- "$work"' EXIT
inputs=$({ printf '%s\n' "$guarded"; sha256sum "${files[@]}" .env; } | sha256sum)
inputs=${inputs%% *}

# The CLI does not guarantee image order. Query each service by name.
if (( ${#services[@]} > 1 )); then
    actual=$("${compose[@]}" --env-file .env config --services 2>/dev/null | sort)
    [[ $actual == "$(printf '%s\n' "${services[@]}" | sort)" ]] || fail "Check $stack services."
fi
if [[ $stack == miniflux ]]; then
    # --images includes dependencies, even duplicate PostgreSQL images.
    # Read the service keys from Compose without expanding secrets.
    local_manifest=$("${compose[@]}" --env-file .env config --no-interpolate --no-env-resolution 2>/dev/null) ||
        fail "Could not read the deployed Miniflux project."
fi

available=false
github_status=unavailable
if [[ $1 == config ]]; then
    fetch_manifest
    set -- config --no-interpolate --no-env-resolution
else
    [[ -f $state && ! -L $state ]] || fail "Run update-$stack to select a version."
    read -r -a saved < "$state"
    rm -f -- "$state"
    [[ ${#saved[@]} == $((3 + ${#services[@]})) && ${saved[0]} == "$1" &&
       ${saved[1]} == "$repo" && ${saved[2]} == "$inputs" ]] ||
        fail "Stale selection. Retry update-$stack."
fi

tags=()
summary=()
overrides=()
changed=false
for i in "${!services[@]}"; do
    service=${services[i]}
    image=${images[i]}
    container=$service
    if [[ $stack == miniflux ]]; then
        base=$(manifest_tag "$service" "$image" "deployed Compose" <<< "$local_manifest")
        if [[ $service != miniflux ]]; then container="miniflux-$service"; fi
    else
        args=(config --images)
        if (( ${#services[@]} > 1 )); then args+=("$service"); fi
        base=$("${compose[@]}" --env-file .env "${args[@]}" 2>/dev/null) || fail "Could not read the deployed $service image."
        [[ $base == "$image:"* ]] || fail "Cannot identify $service."
        base=${base#"$image:"}
    fi
    current=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Config.Image}}' "$container")
    [[ $current == "$stack $service $image:"* ]] || fail "Cannot identify $service."
    current=${current#"$stack $service $image:"}
    check_tag "$base"
    check_tag "$current"
    remote=$github_status
    if [[ $1 == config ]]; then
        selected=$base
        if "$available"; then
            remote=$(manifest_tag "$service" "$image" "GitHub master" < "$work/remote")
            (( ${#remote} <= 128 )) || fail "Invalid GitHub tag length."
            if [[ $stack == rtorrent ]]; then
                check_tag "$remote"
                if at_least "$remote" "$base"; then
                    selected=$remote
                elif ! at_least "$base" "$remote"; then
                    # The two tags each win on one component. Keep the host
                    # pair only if it also passes the installed-version check.
                    remote="$remote (ignored)"
                fi
            elif [[ $image == postgres && ( $remote =~ $pg_floating ||
                  ( $remote =~ $pg_stable && ${remote%%.*} != "${current%%.*}" ) ) ]]; then
                remote="$remote (ignored)"
                # A previous image-only update can put the running pair
                # ahead of the host manifest. Keep that pair in this case.
                selected=$(newest "$base" "$current")
            elif [[ $image != postgres && -z $prefix && $remote =~ $short ]]; then
                # A floating X.Y tag has no known patch level. Never infer X.Y.0.
                remote="$remote (ignored)"
            else
                check_tag "$remote"
                selected=$(newest "$base" "$remote")
            fi
        fi
        line="$service: deployed $base, GitHub $remote, installed $current, selected $selected"
        summary+=("$line")
        if ! "$preview"; then echo "$line" >&2; fi
    else
        selected=${saved[i+3]}
        check_tag "$selected"
    fi
    if [[ $image == postgres ]]; then
        [[ ${base%%.*} == "${current%%.*}" && ${selected%%.*} == "${current%%.*}" ]] ||
            fail "PostgreSQL major upgrades require a separate migration."
        # Compare each source, including ignored GitHub tags, before Compose runs.
        pair="$base $current $remote $selected"
        if [[ $service == db ]]; then
            postgres_pair=$pair
        else
            [[ $pair == "${postgres_pair:?}" ]] || fail "PostgreSQL tags differ for db and db-dump."
        fi
    fi
    if ! at_least "$selected" "$current" || ! at_least "$selected" "$base"; then
        fail "Refusing to downgrade $service. Review the deployed and GitHub tags."
    fi
    tags+=("$selected")
    if [[ $selected != "$base" ]]; then changed=true; fi
    overrides+=("\"$service\":{\"image\":\"$image:$selected\"}")
done

# Stdin contains only the validated image map. Keep both host files first.
run_compose() {
    local IFS=,
    if "$changed"; then
        printf '{"services":{%s}}\n' "${overrides[*]}" | "${compose[@]}" -f - --env-file .env "$@"
    else
        "${compose[@]}" --env-file .env "$@"
    fi
}
if "$preview"; then
    run_compose "$@" >/dev/null
    printf '%s\n' "${summary[@]}"
    exit 0
fi
if [[ $1 == up ]] && "$guarded"; then
    # Match the Backrest wrapper. Never start a target stopped for a snapshot.
    export COMPOSE_REMOVE_ORPHANS=0
    if ! status=$(docker exec quiesce /quiesce status --socket /run/quiesce/control.sock --json) ||
        [[ $status != '{"phase":"idle"}' ]]; then
        fail "Cannot confirm Quiesce is idle. Refusing to deploy $stack."
    fi
fi
run_compose "$@"
if [[ $1 != up ]]; then
    next=pull
    if [[ $1 == pull ]]; then next=up; fi
    printf '%s %s %s %s\n' "$next" "$repo" "$inputs" "${tags[*]}" > "$work/state"
    mv -fT -- "$work/state" "$state"
fi
