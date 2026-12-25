# Working in this repo

Each Docker Compose stack has its own directory. Follow the layout in
`README.md` when adding a stack.

## Hosts

- For managed profiles use an explicit `HOST`. Edit the repository's chezmoi
  templates and the private profile. The user runs `make config.apply`.
  Verify the render before pushing settings. Never hand-edit rendered files.
- For manual deployment read `DEPLOY_HOST` and `DEPLOY_PATH` from local settings.
  Keep deployment values in the private configuration and passwords in `passp`.
- Document tested hardware, storage layouts, versions, paths and backup
  windows when they help explain a setup. Keep commands, warnings and
  reasons for configuration choices in the repo, even if private notes
  cover them too. Replace only secrets, unique device or personal identifiers
  and private details with consistent examples. Ask if unsure.
- Verify that `DEPLOY_PATH` is dedicated to homelab before using
  `make deploy.init` on an existing deployment. Never use a shared data root.
  Check `make deploy.diff` before `make deploy`. The host receives files via
  rsync and does not need a Git checkout. Use `STACK=<stack>` to target one
  service group.
- Preserve ownership of writable directories and match each container's
  `PUID` and `PGID` to the host's file permissions. Check that rclone can
  replace its configuration on token refresh and that shared files remain
  accessible to their intended users.
- Keep Compose stacks portable. Verify the destination's storage, Compose
  plugin, startup policy and existing services before a migration.

## Division of labour

- The user commits and pushes; propose the command, stop.
- The user installs Unraid plugins and creates OAuth clients; anything that
  needs a browser is theirs.
- Everything else on the server (copying files, test runs, starting or
  stopping these stacks, creating directories) do without asking.
- Propose a change first, edit after an explicit ok; a question answered in
  the direction of the proposal counts.

## Verifying

A stack is not done because the yaml parses. Run it on the server against a
fake remote or throwaway data as the target uid, check what landed on disk and
who owns it. For cloud-sync the pattern is an `alias` remote pointing at a
/tmp directory, see git history of the first test.
