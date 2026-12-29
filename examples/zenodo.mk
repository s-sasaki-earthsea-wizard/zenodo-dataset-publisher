# Zenodo targets, from https://github.com/s-sasaki-earthsea-wizard/zenodo-dataset-publisher
# Set ZENODO_DATASET, ZENODO_ROOT and ZENODO_OUT for your repository.

ZENODO_VERSION ?= v0.2.1
ZENODO_DATASET ?= example-v1
ZENODO_ROOT    ?= results
ZENODO_OUT     ?= dist/zenodo/$(ZENODO_DATASET)
ZENODO_ENV     ?= sandbox
ZENODO_ARGS    ?=

ZENODO_TOOL = uvx --from git+https://github.com/s-sasaki-earthsea-wizard/zenodo-dataset-publisher@$(ZENODO_VERSION) zenodo-dataset
ZENODO_CONFIG = --config "zenodo/$(ZENODO_DATASET)/dataset.toml"

.PHONY: zenodo-list zenodo-package zenodo-verify zenodo-draft zenodo-status zenodo-publish

zenodo-list: ## Count the files that go into each archive of the dataset
	$(ZENODO_TOOL) list $(ZENODO_CONFIG) --root "$(ZENODO_ROOT)"

zenodo-package: ## Build the Zenodo package (ZENODO_ARGS=--resume keeps finished archives)
	$(ZENODO_TOOL) build $(ZENODO_CONFIG) --root "$(ZENODO_ROOT)" --out-dir "$(ZENODO_OUT)" $(ZENODO_ARGS)

zenodo-verify: ## Read the Zenodo package back and check every checksum
	$(ZENODO_TOOL) verify --out-dir "$(ZENODO_OUT)"

zenodo-draft: ## Create or update the draft on ZENODO_ENV (default sandbox); publishes nothing
	$(ZENODO_TOOL) draft $(ZENODO_CONFIG) --out-dir "$(ZENODO_OUT)" --env $(ZENODO_ENV)

zenodo-status: ## Compare the draft on ZENODO_ENV with the package
	$(ZENODO_TOOL) status $(ZENODO_CONFIG) --out-dir "$(ZENODO_OUT)" --env $(ZENODO_ENV)

zenodo-publish: ## Publish the draft (CONFIRM=<id> SUMS_SHA256=<sha256>); the DOI cannot be undone
	$(ZENODO_TOOL) publish $(ZENODO_CONFIG) --out-dir "$(ZENODO_OUT)" --env $(ZENODO_ENV) \
	  --confirm "$(CONFIRM)" --sums-sha256 "$(SUMS_SHA256)"
