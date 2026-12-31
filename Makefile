# Everyday commands of this checkout. They wrap uv (the project's package manager):
# `make` alone lists them.

.DEFAULT_GOAL := help
.PHONY: help install uninstall run tui doctor test lint format typecheck check

# Where `make install` puts the commands. It must be on your PATH.
BIN_DIR ?= $(HOME)/.local/bin
COMMANDS := bifrost bifrost-server

help: ## list the commands
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  make %-10s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## install bifrost on this machine: dependencies into .venv, commands into BIN_DIR
	uv sync --all-extras
	mkdir -p "$(BIN_DIR)"
	@for name in $(COMMANDS); do \
	  ln -sfn "$(CURDIR)/bin/$$name" "$(BIN_DIR)/$$name" || exit 1; \
	  echo "linked $(BIN_DIR)/$$name"; \
	done
	@case ":$$PATH:" in \
	  *":$(BIN_DIR):"*) \
	    echo "installed: run 'bifrost' from any directory (it runs this checkout)";; \
	  *) \
	    echo "installed, but $(BIN_DIR) is NOT on your PATH. Add this line to your shell profile:"; \
	    echo "  export PATH=\"$(BIN_DIR):\$$PATH\"";; \
	esac

uninstall: ## remove the commands from BIN_DIR (the checkout, .venv and your state stay)
	@for name in $(COMMANDS); do \
	  link="$(BIN_DIR)/$$name"; \
	  if [ "$$(readlink "$$link" 2>/dev/null)" = "$(CURDIR)/bin/$$name" ]; then \
	    rm "$$link" && echo "removed $$link"; \
	  else \
	    echo "left alone: $$link is not a link to this checkout"; \
	  fi; \
	done

run: ## run the CLI without installing it: make run ARGS="status"
	bin/bifrost $(ARGS)

tui: ## open the terminal UI: make tui [ARGS="--project my-app"]
	uv run --quiet --all-extras python -m bifrost tui $(ARGS)

doctor: ## check the installation and the registrations in the MCP clients
	bin/bifrost doctor

test: ## run every test
	uv run --all-extras python -m pytest -n auto -q

lint: ## ruff: lint and check the formatting
	uv run ruff check bifrost tests
	uv run ruff format --check bifrost tests

format: ## ruff: format and fix what can be fixed
	uv run ruff format bifrost tests
	uv run ruff check --fix bifrost tests

typecheck: ## pyright (strict)
	uv run --all-extras python -m pyright

check: lint typecheck test ## everything a change must pass: lint, types, tests
