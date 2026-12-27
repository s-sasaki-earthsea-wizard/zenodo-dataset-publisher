.DEFAULT_GOAL := help
.PHONY: help test lint check-secrets

help: ## Show this help
	@awk 'BEGIN { FS = ":.*## " } /^[a-z-]+:.*## / { printf "  %-15s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

test: ## Run the tests (no network)
	uv run --locked pytest

lint: ## Check the code with ruff
	uv run --locked ruff check .

check-secrets: ## Look for keys and tokens in the whole history (gitleaks)
	gitleaks git --redact --no-banner .
