# remarkling — reMarkable Ink Bridge

A bridge between agents and a reMarkable tablet: push documents to the tablet with device specific rendering, have the agent monitor your annotations and respond.

* UI to view the content of the tablet
* MCP interface
* Pipeline for transcription and storage

## Deployment

remarkling ships as a container image plus a jsonnet library that renders its Kubernetes objects. This repo publishes releases and deploys nothing itself: a deployment pins a release of the library and moves the pin when a new one appears.

- **Releases.** `deploy/jsonnet/VERSION` is the release version. Release `vX.Y.Z` publishes the image `ghcr.io/derfred/remarkling:X.Y.Z`, a GitHub release, and the library at tag `vX.Y.Z`; release images are never overwritten. Cut one with the **Release** workflow (a `patch`/`minor`/`major` bump) or `scripts/release.sh [patch|minor|major]` on `main` — the commit is tested first. CI (`.github/workflows/ci.yml`) runs the tests on every push and builds `sha-<full sha>` images for trying a commit out; `.github/workflows/ghcr-cleanup.yml` deletes those weekly once 30 days old.
- **Manifests.** Vendor the library and render it:

  ```jsonnet
  local remarkling = import 'github.com/derfred/remarkling/deploy/jsonnet/main.libsonnet';
  remarkling.objects(remarkling.config {
    host: 'remarkling.example.com',
    env: { RETENTION_DAYS: '180' },
  })
  ```

  e.g. `jb install github.com/derfred/remarkling/deploy/jsonnet@vX.Y.Z`. That gives the Deployment and the Service (`<name>.<namespace>`, port 80). Every setting and its default is in [deploy/jsonnet/config.libsonnet](deploy/jsonnet/config.libsonnet). The library renders no Ingress, no Namespace, no Secret and no RBAC — the deployment provides those. `host` is optional: the public hostname, so `/mcp` accepts it.
- **Credentials** come from the Secret named by `secretName` (default `remarkling-secrets`): every key becomes an env var ([inkbridge/config.py](inkbridge/config.py)); `RM_DEVICE_TOKEN` is the one it needs. Env is read only at start, so restart the Deployments after a credential changes. Non-secret settings go in the library's `env`.
- **Database.** By default `DATABASE_URL` comes from the Secret `postgres-app`, key `uri` — what CloudNativePG generates for a Cluster named `postgres`. Point `database` at another Secret, or set it to `null` for SQLite, which also needs `storage: { persistent: true }` (`DATA_DIR` then holds only the SQLite file). Tables are created on start; schema changes are append-only migrations in [inkbridge/store/schema.py](inkbridge/store/schema.py), and a release can roll back onto a newer schema unless a `BREAKING` step is involved (the rules are there).
- **Topology.** With Postgres, two Deployments, `<name>` (the server) and `<name>-poller`, sharing only the database. Both roll over only after 60 s ready (`rollout.minReadySeconds`); ready means `/readyz` (the database answers; the poller opened it and runs), `/healthz` is liveness only. With SQLite, server and poller are one pod (`Recreate`). For about a minute both versions run — safe: the change feed admits one writer and migrations keep older releases working.
- **Access control.** The app does no authentication; whoever can reach it can use every route. Access is the infrastructure's job:

  | Realm  | Paths                                        | Typical clients                    |
  | ------ | -------------------------------------------- | ---------------------------------- |
  | API    | `/api/` (and `/docs`, `/openapi.json`)       | agents, scripts, web UI, Shortcuts |
  | MCP    | `/mcp`                                       | claude.ai connector, in-cluster agents |
  | upload | `/upload/<token>`                            | agents' shells (`curl -T`)         |
  | public | `/healthz`, `/readyz`, `/`, `/ui/`           | probes; the UI's static files      |

  Put an auth proxy in front of each realm except upload: its URLs carry their own credential, a random token that expires after `UPLOAD_TTL_S` (15 min), works for one upload, and its grant (SHA-256 only) is kept in the store so it survives restarts. With oauth2-proxy, `--skip-auth-route=^/upload/`; with ingress-nginx, a separate Ingress for the prefix without auth annotations; either way allow `UPLOAD_MAX_MB` (50 MB) of body. `create_upload` builds its URL from the request that reached `/mcp` (`X-Forwarded-Proto/-Host/-Prefix`, else `Host`), or `PUBLIC_URL` if set — no per-environment configuration. Internally, restrict who can reach the Service (NetworkPolicy or a mesh).

All settings are environment-only, read at start: [inkbridge/config.py](inkbridge/config.py), [.env.example](.env.example), [deploy/jsonnet/config.libsonnet](deploy/jsonnet/config.libsonnet). The ones that shape what runs: `DATABASE_URL`/`DATA_DIR`, `RETENTION_DAYS` (events, ink versions and stroke lists; transcripts, the text index and stored strokes are not pruned), `TEXT_INDEX`/`TEXT_INDEX_MAX_MB` (the poller's full-text index), `RM_NOTIFICATIONS_URL`/`POLL_INTERVAL_S`/`POLL_FALLBACK_S` (the poller holds the cloud's notifications websocket, `wss://<RM_SYNC_HOST>/notifications/ws/json/1`, and polls on a timer only without one), and transcription: `TRANSCRIBER_URL` points at an external HTTP reading service — the wire contract is the docstring of [inkbridge/reading/http_recognizer.py](inkbridge/reading/http_recognizer.py) — or `TRANSCRIBER=module:attr` names a recognizer addon of your own ([inkbridge/reading/recognizer.py](inkbridge/reading/recognizer.py)). Readings become transcripts as a page's ink changes, searchable and readable like any other text.

The cloud transport caches root, index, metadata and content blobs in the store, keyed by hash and pruned to what the current root references: server and poller share them, a restart refetches nothing, and an idle poll is a single `GET /sync/v4/root`. The cloud limits that request (429): each process remembers the root for 10 s (`ROOT_MAX_AGE_S` in [inkbridge/tablet/cloud.py](inkbridge/tablet/cloud.py)), asks again as soon as the change feed has moved on, reads from the last state seen while it is refused, and lets writes wait for it. The cache explorer UI is served at `/ui/` (public realm, static files, no data of its own); its REST API is under `/api/cache/`, see the guide.

## Setting up an agent over MCP

Add `https://<host>/mcp` as a custom connector in claude.ai, with whatever credentials the proxy in front of `/mcp` asks for. The MCP tools are a thin layer over the HTTP API; agents with a shell use that directly — its reference is [inkbridge/server/guide.md](inkbridge/server/guide.md), served at `/api/guide`. The same pipeline is also reachable as `inkbridge push` (CLI) and the iPhone Shortcut (share sheet → `POST /api/docs` with `url` or `file`).

What an agent does with a document on the tablet:

- **Push content.** MCP `push` for what fits through the model's output; for anything big, `create_upload(title, kind)` returns a one-time upload URL and the command to run:

  ```sh
  curl -sS --fail-with-body -T spec.md 'https://<host>/upload/<token>'   # create_upload(..., kind="markdown")
  # {"doc_id": "rm-abc123", "title": "Spec", "tablet_paths": ["/Inbox/Spec · rm-abc123"], ...}
  ```

  `kind` is `pdf` (default), `html`, `markdown` or `rmdoc`. The URL needs no other credential, is good for 15 minutes, and is safe to retry (a completed upload answers the same result again). The answer is always `{doc_id, title, tablet_paths, layout, uuid, ink_version}`.
- **What gets pushed.** Markdown, HTML and URLs render to one document of tall scrolling pages, cut over 5,000 mm or at page breaks (where cuts land: [inkbridge/push/render/cuts.py](inkbridge/push/render/cuts.py)); a PDF keeps its own pages unless `layout="tall"` joins them into one flowing page ([inkbridge/push/joinpdf.py](inkbridge/push/joinpdf.py)); an `.rmdoc` goes to `/Inbox` unchanged, as a new copy with its own UUID. The server's instructions tell the agent to send source, never a PDF made from it.
- **Follow annotations.** Keep the `doc_id` and `ink_version` from the push, and read what was written afterwards: `changes` (MCP) or a long poll on `GET /api/changes`, `GET /api/docs/{doc}/ink?since=V`, `/strokes?since=`, page images `/pages/{n}.png`, `render.pdf`. An ink version is the set of `.rm` file hashes in the document's cloud index — opening or moving the document changes none of them — and stroke IDs inside a page are stable, so "what is new since V" is answered per stroke.
- **Read.** Ink comes as regions with the printed text beside them, or as pen points; text as print/typed/highlights per page; and if the deployment transcribes, handwriting arrives as transcripts (`/text`, search). Push a document, annotate it on the tablet, and the next `changes` carries it.

## Local development

```sh
uv sync                            # .venv from uv.lock, dev group included
uv run playwright install chromium # the push renderer and tests/render
uv run inkbridge register <code>   # code from my.remarkable.com/device/desktop/connect
cp .env.example .env               # fill in RM_DEVICE_TOKEN
uv run inkbridge serve             # the HTTP API and MCP on :8000
uv run inkbridge poller            # change feed, text index, stroke import, transcription
uv run inkbridge push spec.html
uv run pytest                      # SQLite; with TEST_DATABASE_URL (a Postgres URL), Postgres as well
(cd web && npm ci && npm run build)  # the cache explorer UI at /ui/; the tests don't need it
```

Add or bump dependencies with `uv add <pkg>` (or `uv add --dev <pkg>`) and commit `uv.lock`. Configuration is environment-only; see [inkbridge/config.py](inkbridge/config.py) and [.env.example](.env.example).

`inkbridge/` is layered: `document` and `store` stand alone, `tablet` builds on both, `push` and `reading` on `tablet`, `bridge.py` on those, and the entry points (`server/`, `poller.py`, `cli.py`) on the bridge; [tests/test_layers.py](tests/test_layers.py) checks it. What each module is, its docstring says; the internals worth knowing when hacking:

- the change feed (one observation per sync, events with cursors, single writer): [inkbridge/tablet/changes.py](inkbridge/tablet/changes.py)
- the stored-strokes data model (tables, migrations): [inkbridge/store/schema.py](inkbridge/store/schema.py), [inkbridge/tablet/strokes.py](inkbridge/tablet/strokes.py)
- the transcription process and the recognizer interface: [inkbridge/reading/transcribe.py](inkbridge/reading/transcribe.py), [inkbridge/reading/recognizer.py](inkbridge/reading/recognizer.py)
- rendering and its approximations versus the real tablet: [inkbridge/document/renderer.py](inkbridge/document/renderer.py), [tests/render/README.md](tests/render/README.md)
- log format (one JSON object per line, shaped for Loki): [inkbridge/logs.py](inkbridge/logs.py)

The poller wakes on the cloud's notifications websocket (2 s debounce per message, a reconnect triggers one too) and runs a safety poll every `POLL_FALLBACK_S` (900 s) while it is up; without a socket it polls every `POLL_INTERVAL_S` (60 s). After each observation it indexes text, imports strokes that were on the tablet before, and transcribes due pages, one item at a time.

Assumptions only a real tablet and cloud can confirm: tall-page zoom-to-width scrolling; ink on PDF pages at 227 .rm units per inch, x = 0 at the page's centre; the sync15 blob flow and the notifications websocket shape (the poller should log `notification received` with `event` `SyncComplete` within seconds of annotating); that the tablet takes grown PDFs and typed-text-only pages from `addpages.py`; that it picks up renames/tags/pins. Rendering is checked on synthetic documents in `tests/render/` (needs the chromium installed above), never a real one.

For UI work on the cache explorer, run `inkbridge serve` on :8000 and `npm run dev` in `web/`: Vite serves the app on http://localhost:5173/ui/ with hot reload and proxies `/api` to the server.
