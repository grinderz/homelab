"""Workstation entry point for Make's remote commands and file transfers."""

import json
import os
import re
import shlex
import subprocess
import sys
from glob import glob
from pathlib import Path

# Python -I omits the script directory as well as PYTHONPATH. Import only
# from our own scripts directory, never from the checkout or a user site.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import profile

from komodo_check import IMAGE_SCRIPT, IMAGES
from remote import Remote

MANAGED = (
    ".env",
    "compose.override.yaml",
    "config/*.filter",
    "config/*.yml",
    "config/*.yaml",
    "config/*.json",
)
# rclone rewrites its token on refresh. Only the initial seed can send it.
TOKEN = "config/rclone.conf"
PROTECTED = (*MANAGED, TOKEN)
COPY = (
    "--relative",
    "--no-implied-dirs",
    "--checksum",
    "--times",
    "--perms",
    "--chmod=F600",
)

# Exclusions also hide protected files from the host-only preview. The
# Docker host installs the Quiesce client in Backrest's live bind mount.
EXCLUDE = (
    ".git",
    ".agents",
    ".aws",
    ".claude",
    ".codex",
    ".idea",
    ".ruff_cache",
    ".DS_Store",
    "/local.mk",
    ".homelab-deploy",
    # Apprise writes runtime state alongside the managed channel file.
    "config/store",
    "config/.scheduler.pid",
    "config/*.guard",
    "**/bin/quiesce",
    "**/bin/.quiesce.*",
)
# Anchored at the transfer root. A stack's own scripts and tests must travel.
ROOT_ONLY = (
    "/chezmoi",
    "/chezmoi*.toml",
    "/scripts",
    "/tests",
    "/config.mk",
    "/AGENTS.md",
    "/CLAUDE.md",
)


def rsync(*args, preview=False):
    # Protect paths containing spaces from reinterpretation by the remote shell.
    command = ["rsync", "-s"]
    if preview:
        # Only the dry run requests a deletion list. A corrected profile
        # cannot establish where an older deployment still stores data.
        listing = subprocess.check_output([*command, "--dry-run", "--delete", *args])
        sys.stdout.buffer.write(
            re.sub(rb"(?m)^deleting +", b"host only (kept) ", listing)
        )
    else:
        subprocess.run([*command, *args], check=True)


def copy_settings(base, files, destination, *options):
    # Keep SSH options relative to the checkout for preflight and rsync alike.
    # With --relative only the path following /./ is reproduced at the receiver.
    sources = [f"{base.absolute()}/./{name}" for name in files]
    rsync(*COPY, *options, "--", *sources, destination)


def check_dirs(base, stacks):
    for stack in stacks:
        path = base / stack
        if any(p.is_symlink() for p in (path, path / "config", path / "bin")):
            raise SystemExit(f"Refusing a symlink in {stack}, config or bin")


def preflight(remote, stacks, selected, mode="secrets"):
    # A trailing slash can make rsync follow the final symlink.
    # Check both ends, including the whole deployment when adopting a marker.
    check_dirs(Path.cwd(), selected)
    paths = shlex.join(f"{remote.root}/{s}" for s in selected)
    before = f"""for stack in {paths}; do
    if [ -L "$stack" ] || [ -L "$stack/config" ] || [ -L "$stack/bin" ]; then
        echo "Refusing a symlink in $stack, config or bin" >&2
        exit 1
    fi
done"""
    remote.script("deploy-root.sh", remote.root, mode, *stacks, before=before)


def deploy(remote, mode, stacks, stack):
    if remote.managed:
        profile.run("deploy", os.environ["HOST"], os.environ["HOMELAB_CONFIG"])
    selected = [stack] if stack and mode != "deploy.init" else stacks
    preflight(remote, stacks, selected, mode)
    if mode == "deploy.init":
        return

    # A tag change can leave both size and mtime unchanged. New files land
    # as the SSH user. Existing config directories keep the container's UID/GID.
    options = ["-av", "--checksum", "--no-owner", "--no-group"]
    # The helper is installed separately. A routine deploy must neither
    # overwrite it with a checkout copy nor delete it from a running stack.
    for name in IMAGES:
        if stack and stack != name:
            continue
        directory = Path(name) / "scripts"
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise SystemExit(f"Use a real directory for {name} scripts")
        options.append(f"--exclude=/{'' if stack else name + '/'}{IMAGE_SCRIPT}")
    for pattern in EXCLUDE if stack else EXCLUDE + ROOT_ONLY:
        options.append(f"--exclude={pattern}")
    for pattern in PROTECTED:
        options.extend([f"--exclude={pattern}", f"--filter=P {pattern}"])
    # Keep runtime state in config/ (e.g. Apprise store/, .scheduler.pid,
    # *.guard). Obsolete versioned files there must be removed by hand.
    # Protect the directory itself too when it exists only on the host.
    options.append("--filter=P config/***")
    prefix = f"{stack}/" if stack else ""
    rsync(
        *options,
        f"./{prefix}",
        f"{remote.host}:{remote.root}/{prefix}",
        preview=mode == "deploy.diff",
    )


def deploy_images(remote, target, stacks, stack):
    if not remote.managed or stack or os.getenv("ARGS"):
        raise SystemExit("Use HOST without STACK or ARGS for image helpers")
    host, config = os.environ["HOST"], os.environ["HOMELAB_CONFIG"]
    settings = profile.profile(Path(config), host)
    profile.run("deploy", host, config, settings=settings)
    selected = profile.image_sources(settings)
    if not selected:
        raise SystemExit("Set komodo_images for the selected host")
    for name in selected:
        require_stack(name, stacks)

    source = Path(IMAGE_SCRIPT)
    if (
        source.parent.is_symlink()
        or source.is_symlink()
        or not source.is_file()
        or not source.stat().st_size
    ):
        raise SystemExit("Expected a nonempty regular image helper")

    # Check every destination before the first transfer. Reuse the read-only
    # marker check even on apply. This command never adopts a checkout.
    check_dirs(Path.cwd(), selected)
    before = f"""root={shlex.quote(remote.root)}
test -f "$root/.homelab-deploy" || {{ echo "Missing deployment marker" >&2; exit 1; }}
for name in {shlex.join(selected)}; do
    stack="$root/$name"
    file="$stack/{IMAGE_SCRIPT}"
    if [ "$(realpath "$stack")" != "$stack" ] || [ ! -f "$stack/compose.yaml" ] ||
       [ -L "$stack/compose.yaml" ] || [ -L "$stack/scripts" ] || [ -L "$file" ] ||
       {{ [ -e "$stack/scripts" ] && [ ! -d "$stack/scripts" ]; }} ||
       {{ [ -e "$file" ] && [ ! -f "$file" ]; }}; then
        echo "Check existing stack and linked paths for $name" >&2
        exit 1
    fi
done"""
    remote.script("deploy-root.sh", remote.root, "deploy.diff", *stacks, before=before)
    # --relative creates a missing scripts directory without copying its siblings.
    options = ["--relative", "--checksum", "--itemize-changes"]
    if target == "deploy.images.diff":
        options.append("--dry-run")
    for name in selected:
        print(f"== {name}", flush=True)
        rsync(*options, "--", IMAGE_SCRIPT, f"{remote.host}:{remote.root}/{name}/")


def local_files(base, stacks, patterns):
    # Shell glob semantics: include .env explicitly, skip hidden config files.
    for stack in stacks:
        for pattern in patterns:
            for name in sorted(glob(f"{stack}/{pattern}", root_dir=base)):
                path = base / name
                if path.is_file() and not path.is_symlink():
                    yield name


def pull(source, destination, selected):
    destination.mkdir(parents=True, exist_ok=True)
    check_dirs(destination, selected)
    # Don't import remote directory modes. Tighten any existing files first.
    for name in local_files(destination, selected, PROTECTED):
        (destination / name).chmod(0o600)
    # Only descend into known stacks. Never include a nested .env.
    filters = ["--exclude=/*/config/.*"]
    for stack in selected:
        for pattern in ("", "config/", *PROTECTED):
            filters.append(f"--include=/{stack}/{pattern}")
    rsync(
        "-rt",
        "--omit-dir-times",
        "--checksum",
        "--chmod=F600",
        "--prune-empty-dirs",
        *filters,
        "--exclude=*",
        source,
        f"{destination.absolute()}/",
    )


def standalone_files(source, selected):
    check_dirs(source, selected)
    files = list(local_files(source, selected, MANAGED))
    if not files:
        raise SystemExit(f"No settings found for {' '.join(selected)}")
    if source.samefile(Path.cwd()):
        for name in files:
            Path(name).chmod(0o600)
    else:
        # Standalone only: refresh the gitignored checkout before sending it.
        copy_settings(source, files, "./")
    return files


def push(remote, stacks, selected, root):
    if remote.managed:
        base, files, expected = profile.run(
            "files", os.environ["HOST"], os.environ["HOMELAB_CONFIG"], *selected
        )
        if not files:
            raise SystemExit("No settings for the selected stack")
    elif not os.environ.get("SECRETS_SOURCE"):
        raise SystemExit("Set HOST or an explicit SECRETS_SOURCE")

    preflight(remote, stacks, selected)
    if remote.managed:
        # SSH can block on a key prompt. Recheck the entire profile against
        # the same render without querying the password store a second time.
        profile.safe_dir(base)
        check_dirs(base, selected)
        if profile.compare(base, expected):
            raise SystemExit(
                "Profile changed during SSH verification. Review config.diff before retrying."
            )
    else:
        base = Path.cwd()
        files = standalone_files(Path(os.environ["SECRETS_SOURCE"]), selected)
    copy_settings(base, files, root)
    return sorted({name.split("/")[0] for name in files})


def pull_directory(remote, stacks, selected):
    if remote.managed:
        base, _, _ = profile.run(
            "transfer", os.environ["HOST"], os.environ["HOMELAB_CONFIG"], *selected
        )
    else:
        if not os.getenv("PULL_DIR"):
            raise SystemExit("Set PULL_DIR to a directory")
        base = Path(os.environ["PULL_DIR"])

    preflight(remote, stacks, selected)
    if remote.managed:
        profile.check_pull_dir(base)
    return base


def seed_rclone(base, root):
    check_dirs(base, ["cloud-sync"])
    token = base / "cloud-sync" / TOKEN
    if token.is_symlink() or not token.is_file() or not token.stat().st_size:
        raise SystemExit("Expected a nonempty regular rclone.conf")
    token.chmod(0o600)
    copy_settings(base, [token.relative_to(base)], root, "--ignore-existing")


def secrets(remote, action, stacks, stack):
    os.umask(0o077)
    selected = [stack] if stack else stacks
    root = f"{remote.host}:{remote.root}/"
    if action == "secrets.push":
        owners = push(remote, stacks, selected, root)
    elif action == "secrets.pull":
        destination = pull_directory(remote, stacks, selected)
        return pull(root, destination, selected)
    else:
        if stack and stack != "cloud-sync":
            raise SystemExit("secrets.seed-rclone requires cloud-sync")
        owners = ["cloud-sync"]
        seed_rclone(pull_directory(remote, stacks, owners), root)
    remote.script("secrets-chown.sh", *owners, before=f'cd "{remote.root}"')


def require_stack(name, stacks):
    if name not in stacks:
        raise SystemExit(f"Unknown stack '{name}'. Choose from: {' '.join(stacks)}")


def compose_settings(remote):
    if not remote.managed:
        return {}
    settings = profile.profile(Path(os.environ["HOMELAB_CONFIG"]), os.environ["HOST"])
    if (settings["deploy_host"], settings["deploy_path"]) != (remote.host, remote.root):
        raise SystemExit("Deployment target changed during verification")
    return settings


def stack_command(remote, target, stacks):
    action, _, name = target.partition(".")
    importing = target in ("komodo.plan", "komodo.import", "komodo.images")
    if importing and (not remote.managed or os.getenv("STACK") or os.getenv("ARGS")):
        raise SystemExit("Use HOST without STACK or ARGS for Komodo registration")
    if not importing and target != "up.backrest":
        require_stack(name, stacks)

    overlay = ""
    settings = compose_settings(remote)
    if remote.managed and action != "logs":
        host, config = os.environ["HOST"], os.environ["HOMELAB_CONFIG"]
        managed = profile.komodo_stacks(settings)
        # Registration configures Core. Only runtime actions need a bypass.
        if not importing and name in managed:
            if os.getenv("KOMODO_BYPASS") != "1":
                raise SystemExit(
                    f"Managed by Komodo. Use procedure update-{name} or make logs.{name}."
                )
            print(
                f"Warning: KOMODO_BYPASS for {name}. Check backup activity and stop concurrent deployments.",
                file=sys.stderr,
            )
            if name in profile.image_sources(settings):
                print(
                    f"Make uses the deployed {name} tag. Starting it can downgrade the running image.",
                    file=sys.stderr,
                )
        if importing and not managed:
            raise SystemExit("Select komodo_stacks in the host profile first")
        if managed and (importing or name == "komodo"):
            import komodo

            _, _, expected = profile.run(
                "files", host, config, "komodo", settings=settings
            )
            if importing:
                return komodo.adopt(
                    remote,
                    managed,
                    expected,
                    target == "komodo.import",
                    image_sources=profile.image_sources(settings),
                    configure_images=target == "komodo.images",
                )
            overlay = komodo.overlay_check(
                remote.root, managed, expected["komodo/config/stacks.yaml"]["contents"]
            )
    remote.compose(
        action,
        name,
        os.getenv("ARGS", ""),
        overlay=overlay,
        protect_project=bool(settings.get("komodo_stacks")),
    )


def main(target):
    host, root = os.environ["DEPLOY_HOST"], os.environ["DEPLOY_PATH"]
    if not host or not root:
        raise SystemExit("DEPLOY_HOST / DEPLOY_PATH not set, see local.mk.example")
    if host.startswith("-"):
        raise SystemExit("DEPLOY_HOST must be an SSH destination, not an option")
    if not profile.valid_deploy_path(root):
        raise SystemExit(
            "DEPLOY_PATH must be an absolute directory below root without wildcards, quoting, control characters or . and .. components"
        )
    remote = Remote(host, root, os.environ["DEPLOY_SSH"], bool(os.getenv("HOST")))
    stacks = os.environ["STACKS"].split()
    if any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", s) for s in stacks):
        raise SystemExit("Invalid stack name")
    stack = os.getenv("STACK")
    if stack is not None:
        require_stack(stack, stacks)

    komodo_mounts = {}
    if (
        target in ("backup.preflight", "backup.configure", "update.backrest")
        and remote.managed
    ):
        settings = compose_settings(remote)
        seed = settings.get("backrest_seed", {})
        entry = seed.get("admin_entry", "")
        if "admin_entry" in seed and (not isinstance(entry, str) or not entry):
            raise SystemExit("Set backrest_seed.admin_entry to a password-store entry")
        # A previously deployed override may still contain the Komodo binds.
        # Reject a missing entry before an anonymous preflight or image pull.
        komodo_mounts = profile.komodo_mounts(settings)
        if target == "backup.configure" and komodo_mounts:
            profile.validate_storage(settings)
        os.environ["BACKREST_ADMIN_ENTRY"] = entry

    if target in ("deploy", "deploy.diff", "deploy.init"):
        deploy(remote, target, stacks, stack)
    elif target in ("deploy.images", "deploy.images.diff"):
        deploy_images(remote, target, stacks, stack)
    elif target in ("secrets.pull", "secrets.push", "secrets.seed-rclone"):
        secrets(remote, target, stacks, stack)
    elif target == "ps":
        remote.ps(
            stacks, protect_project=bool(compose_settings(remote).get("komodo_stacks"))
        )
    elif target == "shell":
        remote.run()
    elif target == "networks":
        remote.run(f'sh "{root}/networks.sh"')
    elif target == "docker.usage":
        remote.script("scripts/docker-usage.sh")
    elif target == "backup.preflight":
        if stack or os.getenv("ARGS"):
            raise SystemExit("Use backup.preflight without STACK or ARGS")
        import backup_preflight

        backup_preflight.check(remote)
    elif target == "backup.configure":
        subprocess.run(
            [sys.executable, "-IB", "backrest/scripts/configure.py", *remote.ssh, host],
            env=os.environ | {"KOMODO_BACKUP_MOUNTS": json.dumps(komodo_mounts)},
            check=True,
        )
    else:
        stack_command(remote, target, stacks)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except KeyboardInterrupt:
        sys.exit(130)
    except subprocess.CalledProcessError as exc:
        # Never echo the full command, which can include private ARGS.
        sys.exit(exc.returncode)
    except OSError as exc:
        sys.exit(f"Deployment failed: {exc.strerror} ({exc.filename})")
    except (ValueError, TypeError, KeyError) as exc:
        sys.exit(
            f"Deployment failed ({type(exc).__name__}). Check SSH and profile settings."
        )
