.DEFAULT_GOAL := help
.PHONY: help install check lint test format loc

LOC_FILES ?= src/container_stack/*.py
LOC_MAX ?= 2500

YAML_RULES = {document-start: disable, line-length: disable, truthy: {check-keys: false}, \
	comments: {min-spaces-from-content: 1}, indentation: {spaces: 2}}

help: ## List the targets
	@awk -F ':.*## ' '/^[a-z-]+:.*## / {printf "%-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install the locked dependencies
	uv sync --locked

check: lint test loc ## Lint, test and count the lines; run it before you finish

lint: ## Check style, types, Markdown, YAML and shell scripts
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pymarkdown scan --recurse --exclude .venv --exclude .worktrees .
	uv run yamllint --strict -d '{extends: default, ignore: [.venv, .worktrees], rules: $(YAML_RULES)}' .
	@set -e; for script in scripts/*.sh; do [ ! -e "$$script" ] || uv run shellcheck "$$script"; done

test: ## Run the tests, which need no network
	uv run pytest

format: ## Fix style and formatting
	uv run ruff format .
	uv run ruff check --fix .

loc: ## Count the lines in src/ against the cap
	@total=$$(cat $(LOC_FILES) | wc -l | tr -d ' '); \
	echo "$$total lines in $(LOC_FILES) (cap $(LOC_MAX))"; \
	test $$total -le $(LOC_MAX)
