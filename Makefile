.PHONY: replay test build serve health scrape-example smoke lint lintfix check ready openapi openapi-verify spectral typecheck

.DEFAULT_GOAL := check

IMAGE ?= botasaurus-api
PORT ?= 4010
BASE_URL ?= http://localhost:$(PORT)
OPENAPI_FILE ?= openapi.yaml
SPECTRAL_IMAGE ?= stoplight/spectral:6

PYTHON ?= $(shell if [ -f .venv/bin/python3 ]; then echo .venv/bin/python3; else which python3; fi)
RUFF ?= $(shell if [ -f .venv/bin/ruff ]; then echo .venv/bin/ruff; else which ruff; fi)

lint:
	$(RUFF) check .
	$(RUFF) format --check .
	docker run --rm -i hadolint/hadolint < Dockerfile
	$(MAKE) spectral

lintfix:
	$(RUFF) check --fix .
	$(RUFF) format .

spectral:
	docker run --rm -e DO_NOT_TRACK=1 \
		-v "$(CURDIR)":/spec:ro $(SPECTRAL_IMAGE) \
		lint --fail-severity=warn --ruleset /spec/.spectral.yaml /spec/openapi.yaml

openapi:
	$(PYTHON) scripts/export_openapi.py --out $(OPENAPI_FILE)

openapi-verify:
	@tmp=$$(mktemp); \
	trap 'rm -f $$tmp' EXIT; \
	$(PYTHON) scripts/export_openapi.py --out $$tmp && \
	diff -u $(OPENAPI_FILE) $$tmp

check: lint test typecheck openapi-verify

ready: check

test:
	$(PYTHON) -m unittest discover -s tests

typecheck:
	$(PYTHON) -m pyright app tests


GIT_SHA ?= $(shell git rev-parse HEAD 2>/dev/null || echo unknown)

build:
	docker build --build-arg GIT_SHA=$(GIT_SHA) -t $(IMAGE) .

serve: build
	docker run --rm -p $(PORT):4010 \
		--init --shm-size=1gb \
		--read-only --cap-drop ALL --security-opt no-new-privileges:true \
		--tmpfs /tmp:size=512m \
		--tmpfs /home/appuser:size=128m,uid=1000,gid=1000,mode=700 \
		--memory 2g \
		$(IMAGE)

health:
	curl -s $(BASE_URL)/health

scrape-example:
	curl -s -X POST $(BASE_URL)/scrape \
		-H 'Content-Type: application/json' \
		-d '{"url":"https://example.com"}'

smoke:
	./scripts/smoke.sh

# Wall-time replay over scripts/replay_urls.txt against the built image (cold + warm).
REPLAY_SUMMARY ?= replay-summary.json
replay: build
	$(PYTHON) scripts/bench_scrape.py --replay --image $(IMAGE) --summary $(REPLAY_SUMMARY)

# Camoufox render sidecar (engines/camoufox). Not part of `ready`: needs Python 3.14 and Docker.
.PHONY: smoke-camoufox-e2e smoke-camoufox-turnstile test-camoufox lint-camoufox build-camoufox smoke-camoufox
CAMOUFOX_IMAGE ?= camoufox-sidecar:dev

# Unit tests run in a throwaway uv venv on Python 3.14 (the sidecar's runtime), with the image's pinned requirements.
test-camoufox:
	PYTHONPATH=engines/camoufox:. uv run --python 3.14 --no-project \
		--with-requirements engines/camoufox/requirements.txt --with httpx==0.29.0 \
		python -W ignore::DeprecationWarning -m unittest discover -s engines/camoufox/tests

lint-camoufox:
	docker run --rm -i hadolint/hadolint < engines/camoufox/Dockerfile

build-camoufox:
	docker build -f engines/camoufox/Dockerfile -t $(CAMOUFOX_IMAGE) .

smoke-camoufox: build-camoufox
	IMAGE=$(CAMOUFOX_IMAGE) SMOKE_SKIP_BUILD=1 engines/camoufox/smoke/run.sh

# Opt-in, not in CI: needs internet (challenges.cloudflare.com) through the recording proxy.
smoke-camoufox-turnstile: build-camoufox
	IMAGE=$(CAMOUFOX_IMAGE) SMOKE_SKIP_BUILD=1 engines/camoufox/smoke/run-turnstile.sh

# Compose example end to end: API plus sidecar built from this tree.
smoke-camoufox-e2e:
	./scripts/smoke-camoufox-e2e.sh
