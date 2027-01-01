MAKEFLAGS += --warn-undefined-variables

MIN_MAKE_VERSION := 4.4.1
MAKE_VERSIONS := $(shell printf '%s\n' '$(MAKE_VERSION)' '$(MIN_MAKE_VERSION)' | sort -V)
ifneq ($(.SHELLSTATUS),0)
$(error Cannot check the GNU Make version without a working sort -V)
endif
ifneq ($(firstword $(MAKE_VERSIONS)),$(MIN_MAKE_VERSION))
$(error GNU Make $(MIN_MAKE_VERSION) or newer is required (found $(MAKE_VERSION)). On macOS use Homebrew gmake)
endif

.ONESHELL:
.SHELLFLAGS := -o errtrace -o pipefail -o noclobber -o errexit -o nounset -c
SHELL := bash

# Optional standalone settings and workstation SSH options. Never load the
# former shared render automatically. A named profile owns its whole target.
-include local.mk
XDG_CONFIG_HOME ?=
XDG_STATE_HOME ?=
HOMELAB_CONFIG ?= $(or $(XDG_CONFIG_HOME),$(HOME)/.config)/homelab/source/chezmoi.toml
SECRETS_SOURCE ?=
quote = '$(subst ','"'"',$(1))'
CHECK_PYTHON := python3 -I -c 'import sys; sys.version_info >= (3, 14) or sys.exit("Python 3.14+ is required on the workstation")'
PROFILE := python3 -IB scripts/profile.py
REMOTE = python3 -IB scripts/deploy.py $(call quote,$@)
PROFILE_ARGS := $(call quote,$(value HOST)) $(call quote,$(HOMELAB_CONFIG))
ifneq ($(origin HOST),undefined)
ifneq ($(origin HOST),command line)
$(error Supply HOST explicitly on the make command line)
endif
ifneq ($(filter command,$(origin DEPLOY_HOST) $(origin DEPLOY_PATH) $(origin SECRETS_SOURCE)),)
$(error Do not mix HOST with standalone DEPLOY_HOST, DEPLOY_PATH or SECRETS_SOURCE)
endif
# Read both fields from the same TOML snapshot. The separator is a tab
# so repeated spaces in the deployment directory survive Make expansion.
override target := $(shell $(CHECK_PYTHON) && $(PROFILE) target $(PROFILE_ARGS))
ifneq ($(.SHELLSTATUS),0)
$(error Cannot load the homelab deployment target)
endif
tab := $(shell printf '\t')
override DEPLOY_HOST := $(firstword $(target))
override DEPLOY_PATH := $(subst $(DEPLOY_HOST)$(tab),,$(target))
# Also pass overrides defined only in local.mk to the profile verifier.
export HOST HOMELAB_CONFIG XDG_CONFIG_HOME XDG_STATE_HOME
else
HOST :=
export PULL_DIR := .
endif

# Treat paths supplied by the shell literally, including any dollar signs.
# The configuration files may still use Make variables to build the path.
DEPLOY_HOST ?=
DEPLOY_PATH ?=
ifneq ($(origin DEPLOY_PATH),file)
override DEPLOY_PATH := $(value DEPLOY_PATH)
endif
DEPLOY_SSH ?= ssh
ARGS ?=
export DEPLOY_HOST DEPLOY_PATH DEPLOY_SSH SECRETS_SOURCE ARGS
# Emergency recovery is a per-command decision, never a workstation default.
ifneq ($(origin KOMODO_BYPASS),undefined)
ifneq ($(origin KOMODO_BYPASS),command line)
$(error Supply KOMODO_BYPASS=1 explicitly on the make command line)
endif
ifneq ($(value KOMODO_BYPASS),1)
$(error Only KOMODO_BYPASS=1 is valid for emergency recovery)
endif
export KOMODO_BYPASS
endif
ifneq ($(origin KOMODO_REVIEWED),undefined)
ifneq ($(origin KOMODO_REVIEWED),command line)
$(error Supply KOMODO_REVIEWED explicitly on the make command line)
endif
export KOMODO_REVIEWED
endif

# Include linked stack directories so the transfer checks can reject them.
COMPOSE_CANDIDATES := $(addsuffix /compose.yaml,$(wildcard *))
override export STACKS := $(patsubst %/compose.yaml,%,$(wildcard $(COMPOSE_CANDIDATES)))

# Restrict both ends of rsync to an existing stack when requested. An empty
# or misspelled selection must never turn into a full deploy.
ifneq ($(origin STACK),undefined)
ifneq ($(words $(STACK)),1)
$(error Specify one stack from: $(STACKS))
endif
ifeq ($(filter $(STACKS),$(STACK)),)
$(error Unknown stack '$(STACK)'. Choose from: $(STACKS))
endif
override export STACK := $(strip $(STACK))
endif

PRE_COMMIT_VERSION ?= 4.7
PRE_COMMIT ?= uvx pre-commit@$(PRE_COMMIT_VERSION)
RUFF_VERSION ?= 0.17.8
RUFF ?= uvx ruff@$(RUFF_VERSION)
SHELLCHECK_EXCLUDE := -path ./.git
TEST_DIRS := tests backrest/tests cloud-sync/tests miniflux/tests rtorrent/tests
PYTHON_DIRS := scripts backrest/scripts $(TEST_DIRS)


##@ General


.DEFAULT_GOAL := help
.PHONY: help
help: ## Display this help screen
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n  make \033[36m<target>\033[0m\n"} \
		/^[a-zA-Z_0-9\-\\.%]+:.*?##/ { printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2 } \
		/^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) } ' $(MAKEFILE_LIST)

.PHONY: stacks
stacks: ## List stacks
	@printf '%s\n' $(STACKS)


##@ Local configuration


.PHONY: config.check config.status config.diff config.apply config.verify
config.check: ## Validate HOST and render in memory
config.status: ## List changed filenames for HOST
config.diff: ## Show changes by type without printing secrets
config.apply: ## Apply the selected profile locally (interactive)
config.verify: ## Check file contents, modes and stale files
config.check config.status config.diff config.apply config.verify: | check.python
	@$(PROFILE) $(@:config.%=%) $(PROFILE_ARGS)


##@ Deploy


.PHONY: deploy.init deploy.diff deploy networks
deploy.init: ## Mark a verified, existing homelab deployment once (no rsync)
deploy.diff: ## Preview updates and list host-only files kept by deploy (optional STACK=<stack>)
deploy: ## Update the repo or STACK=<stack> on the host without pruning extra files
networks: ## Create the shared docker networks on the host (idempotent)
deploy.init deploy.diff deploy networks: | check.python
	@$(REMOTE)


##@ Secrets (host-side files, gitignored here)


.PHONY: secrets.pull secrets.push secrets.seed-rclone
secrets.pull: ## Fetch host files into profile state or the standalone checkout
secrets.push: ## Send rendered stack settings (SECRETS_SOURCE=. for standalone setups)
secrets.seed-rclone: ## Install a missing cloud-sync token once, never replace it
secrets.pull secrets.push secrets.seed-rclone: | check.python
	@$(REMOTE)


##@ Stacks (on the host)


.PHONY: deploy.images.diff deploy.images
deploy.images.diff: ## Preview only the shared Komodo image helper for selected HOST stacks
deploy.images: ## Transfer only the shared image helper to selected HOST stacks
deploy.images.diff deploy.images: | check.python
	@$(REMOTE)

.PHONY: ps docker.usage komodo.plan komodo.import komodo.images
ps: ## Show containers for configured stacks and report missing .env files
docker.usage: ## Show writable layers and logs for all containers, largest first
komodo.plan: ## Check existing HOST projects and preview missing Komodo resources
komodo.import: ## Create missing Komodo stacks and procedures without deploying
komodo.images: ## Enable reviewed image tag selection for existing HOST stacks without deploying
ps docker.usage komodo.plan komodo.import komodo.images: | check.python
	@$(REMOTE)

# .PHONY takes literal names, so force these pattern rules via a prerequisite.
.PHONY: FORCE
FORCE:

up.%: FORCE | check.python ## docker compose up -d <stack>, ARGS= passes extra flags
	@$(REMOTE)

down.%: FORCE | check.python ## docker compose down <stack>
	@$(REMOTE)

restart.%: FORCE | check.python ## docker compose restart <stack>
	@$(REMOTE)

update.%: FORCE | check.python ## docker compose pull + up -d <stack>
	@$(REMOTE)

logs.%: FORCE | check.python ## docker compose logs -f <stack>
	@$(REMOTE)

compose.%: FORCE | check.python ## docker compose <ARGS> in <stack>, e.g. make compose.cloud-sync ARGS="config"
	@$(REMOTE)

.PHONY: shell
shell: | check.python ## ssh to the host
	@$(REMOTE)


##@ Backups


# Both entry points install the hook client before starting Backrest.
.PHONY: up.backrest update.backrest
up.backrest: ## Start Quiesce, install its client and start Backrest
update.backrest: ## Pull both images and upgrade the idle Backrest stack
up.backrest update.backrest: | check.python
	@$(REMOTE)

.PHONY: backup.validate
backup.validate: ## Validate the plan locally with the published image, without Docker socket access
	image=$$(docker compose -f backrest/compose.yaml --env-file backrest/.env.example config --images quiesce)
	docker run --rm -i \
		--network none --read-only --cap-drop ALL --security-opt no-new-privileges \
		"$$image" validate --config - --show-order < backrest/quiesce.yaml

.PHONY: backup.preflight backup.configure
backup.preflight: ## Read-only Backrest upgrade check, fails if a backup is due in under 30 minutes
backup.configure: ## Configure direct appdata backups and add the optional cloud plan
backup.preflight backup.configure: | check.python
	@$(REMOTE)


##@ Lint


.PHONY: lint
lint: lint.compose lint.shellcheck lint.ruff lint.pre-commit ## Run all linters

.PHONY: lint.compose
lint.compose: ## Validate every stack's compose.yaml against its .env.example
	@for s in $(STACKS); do
		echo "== $$s"
		docker compose --project-directory "$$s" --env-file "$$s/.env.example" -f "$$s/compose.yaml" config -q
	done

.PHONY: lint.shellcheck
lint.shellcheck: ## Run shellcheck on the repo's shell scripts
	find . -type d \( $(SHELLCHECK_EXCLUDE) \) -prune -o -type f -name '*.sh' \
		-exec shellcheck --format=gcc {} +

.PHONY: lint.ruff
lint.ruff: ## Check Python syntax, style and imports
	$(RUFF) check --no-cache --select E4,E7,E9,F,I,UP $(PYTHON_DIRS)
	$(RUFF) format --no-cache --check $(PYTHON_DIRS)

.PHONY: lint.pre-commit
lint.pre-commit: ## Run the pre-commit hooks on every file
	$(PRE_COMMIT) run --all-files $(ARGS)


##@ Tests


.PHONY: check.python
check.python:
ifeq ($(HOST),)
	@$(CHECK_PYTHON)
endif

.PHONY: test
test: | check.python
test: ## Run offline deployment, Docker usage, Backrest, cloud sync, dump, rTorrent and Gatus tests
	@for directory in $(TEST_DIRS); do
		echo "== $$directory"
		python3 -IB -m unittest discover -s "$$directory" -p 'test_*.py'
	done
