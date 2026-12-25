#!/bin/sh
# Run over SSH before stack and settings transfers.
set -eu

root=$1
mode=$2
shift 2
marker=.homelab-deploy

refuse() {
    printf 'Refusing DEPLOY_PATH "%s". %s\n' "$root" "$1" >&2
    exit 1
}

regular() {
    [ ! -L "$1" ] && [ -f "$1" ] && [ -s "$1" ]
}

known_stack() {
    name=$1
    shift
    for stack do
        [ "$stack" != "$name" ] || return 0
    done
    return 1
}

legacy_deployment() {
    # A full deployment has root scripts and metadata. A stack-only
    # deployment can only contain stacks known to this checkout.
    full=false
    if regular Makefile && regular networks.sh && regular secrets-chown.sh; then full=true; fi
    found=false
    for dir in ./* ./.[!.]* ./..?*; do
        [ -e "$dir" ] || [ -L "$dir" ] || continue
        [ ! -L "$dir" ] || return 1
        if [ "$full" = true ]; then
            [ -f "$dir" ] && continue
            [ "$dir" = ./.github ] && continue
        fi
        known_stack "${dir#./}" "$@" || return 1
        regular "$dir/compose.yaml" && regular "$dir/.env.example" || return 1
        found=true
    done
    [ "$found" = true ]
}

case "$mode" in
    deploy|deploy.diff|deploy.init|secrets) ;;
    *) refuse "Unknown deployment operation" ;;
esac

# A trailing slash makes test -L follow the final symlink.
while [ "${root%/}" != "$root" ]; do root=${root%/}; done
[ -n "$root" ] && [ ! -L "$root" ] || refuse "Use a real directory below root"
if [ ! -e "$root" ]; then
    case "$mode" in
        deploy.diff|secrets) exit 0 ;;
        deploy.init) refuse "Expected an existing homelab deployment" ;;
        deploy) mkdir "$root" ;;
    esac
fi
cd "$root"
[ ! . -ef / ] || refuse "The destination resolves to the filesystem root"

if [ -L "$marker" ] || [ -e "$marker" ]; then
    regular "$marker" || refuse "Invalid deployment marker"
    printf '%s\n' homelab-v1 | cmp -s - "$marker" || refuse "Invalid deployment marker"
    exit 0
fi

# Read settings from unmarked installations without adopting them.
# An existing marker must pass validation even for settings-only transfers.
[ "$mode" != secrets ] || exit 0

# Include dotfiles and fail closed if the directory cannot be listed.
entries=$(find . -mindepth 1 -maxdepth 1 -print)
if [ "$mode" = deploy.init ]; then
    legacy_deployment "$@" || refuse "Expected an existing homelab deployment"
elif [ -n "$entries" ]; then
    refuse "Unmarked directory. Verify the destination before running make deploy.init"
fi

[ "$mode" != deploy.diff ] || exit 0
umask 077
set -C
printf '%s\n' homelab-v1 > "$marker"

# Keep the following line last. Make checks it before running this script.
# End of deploy-root.sh
