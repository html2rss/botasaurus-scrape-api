.PHONY: venv replay test build serve health scrape-example smoke lint lintfix check ready openapi openapi-verify spectral typecheck

.DEFAULT_GOAL := check

IMAGE ?= botasaurus-api
PORT ?= 4010
BASE_URL ?= http://localhost:$(PORT)
OPENAPI_FILE ?= openapi.yaml
SPECTRAL_IMAGE ?= stoplight/spectral:6

PYTHON ?= $(shell if [ -f .venv/bin/python3 ]; then echo .venv/bin/python3; else which python3; fi)
RUFF ?= $(shell if [ -f .venv/bin/ruff ]; then echo .venv/bin/ruff; else which ruff; fi)

# First run: host .venv for `make check` (ruff, pyright, tests, PyYAML). Python version follows the Dockerfile, as in CI.
# Reruns reinstall only when a requirements file changed; a .venv on an older Python is recreated.
VENV_PYTHON ?= python3
PY_VERSION := $(shell sed -nE '1,/^FROM python:/s/^FROM python:([0-9]+\.[0-9]+).*/\1/p' Dockerfile)
PY_AT_LEAST = -c 'import sys; sys.exit(sys.version_info[:2] < tuple(map(int, "$(PY_VERSION)".split("."))))'

venv:
	@[ -n "$(PY_VERSION)" ] || { echo "make venv: cannot read X.Y from the Dockerfile's first 'FROM python:' line" >&2; exit 1; }
	@$(VENV_PYTHON) $(PY_AT_LEAST) || { echo "make venv: needs Python >= $(PY_VERSION) (Dockerfile); $(VENV_PYTHON) is $$($(VENV_PYTHON) -V 2>&1). Set VENV_PYTHON=/path/to/python$(PY_VERSION)." >&2; exit 1; }
	@if [ -x .venv/bin/python3 ] && ! .venv/bin/python3 $(PY_AT_LEAST); then \
		echo "make venv: .venv is older than Python $(PY_VERSION); recreating it"; \
		$(VENV_PYTHON) -m venv --clear .venv; \
	fi
	@$(MAKE) --no-print-directory .venv/.installed

.venv/.installed: requirements.txt requirements-dev.txt Dockerfile
	@[ -x .venv/bin/python3 ] || $(VENV_PYTHON) -m venv .venv
	.venv/bin/python3 -m pip install --quiet --upgrade pip
	.venv/bin/python3 -m pip install --quiet -r requirements.txt -r requirements-dev.txt
	PYTHON=.venv/bin/python3 scripts/fetch_requests_bin.sh
	@touch $@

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

# Camoucat render sidecar (engines/camoucat). Not part of `ready`: needs Python 3.14 and Docker.
.PHONY: smoke-camoucat-e2e smoke-camoucat-turnstile test-camoucat lint-camoucat build-camoucat smoke-camoucat
CAMOUCAT_IMAGE ?= camoucat-sidecar:dev

# Unit tests run in a throwaway uv venv on Python 3.14 (the sidecar's runtime), with the image's pinned requirements.
test-camoucat:
	PYTHONPATH=engines/camoucat:. uv run --python 3.14 --no-project \
		--with-requirements engines/camoucat/requirements.txt --with httpx==0.29.0 \
		python -W ignore::DeprecationWarning -m unittest discover -s engines/camoucat/tests

lint-camoucat:
	docker run --rm -i hadolint/hadolint < engines/camoucat/Dockerfile

build-camoucat:
	docker build -f engines/camoucat/Dockerfile -t $(CAMOUCAT_IMAGE) .

smoke-camoucat: build-camoucat
	IMAGE=$(CAMOUCAT_IMAGE) SMOKE_SKIP_BUILD=1 engines/camoucat/smoke/run.sh

# Opt-in, not in CI: needs internet (challenges.cloudflare.com) through the recording proxy.
smoke-camoucat-turnstile: build-camoucat
	IMAGE=$(CAMOUCAT_IMAGE) SMOKE_SKIP_BUILD=1 engines/camoucat/smoke/run-turnstile.sh

# Compose example end to end: API plus sidecar built from this tree.
smoke-camoucat-e2e:
	./scripts/smoke-camoucat-e2e.sh
