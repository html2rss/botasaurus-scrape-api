<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://html2rss.github.io/brand/wordmark-on-dark.svg">
  <img alt="html2rss" src="https://html2rss.github.io/brand/wordmark-on-light.svg" height="48">
</picture>

# Botasaurus Scrape API

Docker-only FastAPI service that uses [Botasaurus](https://github.com/omkarcloud/botasaurus) to fetch rendered HTML and best-effort response metadata for html2rss.

## Who it is for

- Operators self-hosting [html2rss-web](https://github.com/html2rss/html2rss-web) who want browser rendering for JavaScript-heavy or anti-bot pages. Run this service next to the web app and point `BOTASAURUS_SCRAPER_URL` at it.
- Contributors changing the scraper itself.

For everyday feed building, use html2rss-web or the [html2rss gem](https://github.com/html2rss/html2rss). They call this service for you.

## Quick start

Needs Docker and `curl`. The supported run is a hardened container: read-only root filesystem, all capabilities dropped, no-new-privileges, and tmpfs mounts for `/tmp` and the home directory.

```bash
docker run --rm -p 4010:4010 \
  --init --shm-size=1gb \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true \
  --tmpfs /tmp:size=512m \
  --tmpfs /home/appuser:size=128m,uid=1000,gid=1000,mode=700 \
  --memory 2g \
  html2rss/botasaurus-scrape-api:latest
```

From a checkout, `make serve` builds and runs the same container. Then:

```bash
make health           # GET /health
make scrape-example   # POST /scrape for https://example.com
```

Or call the API directly:

```bash
curl -s -X POST http://localhost:4010/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com"}'
```

The request and response fields, status codes and error categories are defined in [`openapi.yaml`](openapi.yaml). A running container also serves `/openapi.json`, `/docs` and `/redoc`.

Images are published to Docker Hub as `html2rss/botasaurus-scrape-api` and, for the Camoucat sidecar, `html2rss/camoucat-sidecar`, each tagged `latest` and the full commit SHA, after CI passes on `main`.

## Documentation

- [Deployment](https://html2rss.github.io/web-application/deployment/): run the scraper with html2rss-web.
- Camoucat engine: set `SCRAPE_ENGINE=camoucat` and `CAMOUCAT_URL`; see `deploy/compose.camoucat.yml` for the API plus sidecar layout. Botasaurus stays the fallback when Camoucat fails. To try Camoucat on a share of scrapes first, set `CAMOUCAT_CANARY_PERCENT` (0-100, default `0` = off; needs `CAMOUCAT_URL` and a non-loopback `EGRESS_BIND_HOST`) and follow [`docs/camoucat-canary.md`](docs/camoucat-canary.md).
- [Environment variables](https://html2rss.github.io/web-application/reference/env-variables/): scraper settings and the timeout chain.
- [Monitoring](https://html2rss.github.io/web-application/reference/monitoring/): health, Sentry and scraper log events.
- [Strategies](https://html2rss.github.io/ruby-gem/reference/strategy/): how html2rss uses this service.

## Contributing

New here? Start at [Development setup](https://html2rss.github.io/get-involved/development-setup/): clone the workspace, run `make bootstrap` and `make doctor`.

Read [`AGENTS.md`](AGENTS.md) for the layers, conventions and contract rules. On first run, `make venv` creates the host `.venv` (needs the Python version in the `Dockerfile`). Before a PR run `make check` (Ruff, Hadolint, Spectral, unit tests, pyright, OpenAPI snapshot). Run `make smoke` when API, Docker or error behavior changes. `make openapi` regenerates `openapi.yaml`; do not hand-edit it.

## License

MIT. See [`LICENSE`](LICENSE).
