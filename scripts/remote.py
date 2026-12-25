"""Run commands on the Docker host. Only the remote shell interprets Compose ARGS."""

import os
import shlex
import subprocess
from pathlib import Path

# When a profile hands any stack to Komodo, implicit project selection
# must not redirect an operation on a different stack to that project.
PROJECT = """\
unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_DISABLE_ENV_FILE COMPOSE_PATH_SEPARATOR COMPOSE_PROFILES || exit 1
if [ -f .env ] && ! awk "/^[^=#]*COMPOSE_(FILE|PROJECT_NAME|ENV_FILES)[[:space:]]*[:=]/ {exit 1}" .env; then
    echo "Review COMPOSE_ project settings in the deployed .env" >&2
    exit 1
fi
"""

# Managed Komodo has one Compose model. A stale override can expose another
# port, and variables in the login shell take precedence over the deployed .env.
KOMODO = """\
for file in compose.override.yaml compose.override.yml docker-compose.override.yaml docker-compose.override.yml; do
    if [ -e "$file" ]; then
        echo "Review unexpected Komodo override: $file" >&2
        exit 1
    fi
done
if [ ! -s compose.yaml ] || [ ! -s .env ] || ! awk "/^[^=#]*COMPOSE_/ { exit 1 }" .env; then
    echo "Check Komodo deployment and .env for missing files or COMPOSE_ settings" >&2
    exit 1
fi
unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES COMPOSE_DISABLE_ENV_FILE COMPOSE_PROFILES COMPOSE_REMOVE_ORPHANS \\
    DATA_DIR BACKUP_DIR PERIPHERY_ROOT_DIRECTORY WEB_BIND PORT KOMODO_HOST TZ SERVER_NAME ADMIN_USERNAME \\
    DATABASE_PASSWORD ADMIN_PASSWORD JWT_SECRET || exit 1
"""


class Remote:
    def __init__(self, host, root, ssh, managed):
        self.host = host
        self.root = root
        self.managed = managed
        self.ssh = [os.path.expanduser(arg) for arg in shlex.split(ssh)]
        if not self.ssh:
            raise SystemExit("Set DEPLOY_SSH to an SSH command")
        # Give rsync the very same argv, overriding any inherited SSH profile.
        # Its -e parser doubles embedded quotes and treats backslashes literally.
        os.environ["RSYNC_RSH"] = " ".join(
            '"' + arg.replace('"', '""') + '"' for arg in self.ssh
        )

    def run(self, command=None, *, tty=False, stdin=None):
        argv = self.ssh.copy()
        if tty:
            argv.append("-t")
        argv.append(self.host)
        if command is not None:
            argv.append(command)
        subprocess.run(argv, stdin=stdin, check=True)

    def script(self, path, *args, before=""):
        # A truncated prefix can exit successfully without doing the work.
        # Check the footer on the receiving side before executing any of it.
        path = Path(path)
        command = f"""set -eu
{before}
script=$(cat)
case "${{script:?Missing {path.name} over SSH}}" in
    *"# End of {path.name}") exec sh -c "$script" sh {shlex.join(args)} ;;
    *) echo "Incomplete {path.name} over SSH" >&2; exit 1 ;;
esac"""
        with path.open("rb") as source:
            self.run(command, stdin=source)

    def ps(self, stacks, *, protect_project=False):
        # One connection, but keep each stack's environment and cwd separate.
        prepare = ""
        if self.managed:
            other = f"else\n{PROJECT}" if protect_project else ""
            prepare = f'if [ "$s" = komodo ]; then\n{KOMODO}{other}fi'
        self.run(f"""cd "{self.root}" || exit 1
status=0
for s in {shlex.join(stacks)}; do
    if [ ! -f "$s/.env" ]; then
        echo "== $s (not configured)"
        continue
    fi
    echo "== $s"
    (
        cd "$s" || exit 1
        {prepare}
        docker compose ps
    ) || status=1
done
exit "$status"
""")

    def compose(self, action, stack, args, *, overlay="", protect_project=False):
        command = f'cd "{self.root}/{stack}" || exit 1\n'
        if self.managed and stack == "komodo":
            command += KOMODO + overlay
        elif protect_project:
            command += PROJECT

        # Both Backrest entry points install the Quiesce client before startup.
        if action == "up" and stack == "backrest":
            self.run(command + f"bash scripts/up.sh {args}")
            return
        if action == "update":
            if stack == "backrest":
                import backup_preflight

                # Pull can take the whole maintenance window. Check the
                # actual queue afterwards, right before starting the upgrade.
                self.run(command + "docker compose pull", tty=True)
                deadline = backup_preflight.check(self)
                if deadline is not None:
                    # Check the host clock again after reconnecting over SSH.
                    command += (
                        'now=$(date +%s%3N) && [ "${#now}" = 13 ] && '
                        f'[ "$now" -le {deadline} ] || '
                        '{ echo "Backrest maintenance window expired." >&2; exit 1; }\n'
                    )
                self.run(command + "bash scripts/up.sh --wait", tty=True)
                return
            invocation = "pull && docker compose up -d"
        else:
            prefix = {
                "up": "up -d",
                "down": "down",
                "restart": "restart",
                "logs": "logs -f --tail=200",
                "compose": "",
            }[action]
            invocation = f"{prefix} {args}" if prefix else args
        self.run(command + "docker compose " + invocation, tty=True)
