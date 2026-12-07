# remarkling — reMarkable Ink Bridge

A bridge between agents and a reMarkable tablet: find and read any document on it, push HTML,
Markdown, PDFs and URLs to it, get handwriting back, and follow what changes.

```
find:   name, tag, folder, full text ─▶ any document on the tablet, by UUID, rm-xxxxxx, path or name
push:   chat / agent / Shortcut / CLI ─▶ render tall PDF + rm-xxxxxx ID ─▶ a folder on the tablet
follow: cloud notification ─▶ poller ─▶ events with a cursor ─▶ GET /api/changes (long poll) / MCP changes
read:   ink since a version ─▶ regions + printed text beside them + images ─▶ the agent reads it
keep:   transcripts and context that agents store, for search and for the next agent
```

It holds no logic of its own about what ink means or what to do about it: no handwriting
recognition, no filing. That is up to the agents using it — or, in a deployment that sets
TRANSCRIBER_URL, an external HTTP reading service (see reading/http_recognizer.py), or TRANSCRIBER,
a recognizer addon of the deployment's own (see reading/recognizer.py); the poller has either
transcribe pages into the same transcripts table as their ink changes.

Agents with a shell use the HTTP API; its instructions are [inkbridge/server/guide.md](inkbridge/server/guide.md),
served at `/api/guide`. The MCP tools are a thin layer over the same methods, for agents without one.

Nothing is tracked by folder: a document is followed by its reMarkable UUID wherever the user files
it. Its ink is the set of `.rm` file hashes in its cloud index: opening or moving a document gives
it a new version but leaves those alone, so they tell new strokes from everything else. An ink
version names one such set. The stroke IDs inside a page are stable, so "what is new since version
X" is answered per stroke.

## Layout

```
inkbridge/
  document/        # the tablet's document format and how to draw it; no I/O
    rmdoc.py       # a document's files (.rmdoc contents): metadata, content, PDF, page .rm, page order
    scene.py       # .rm (v6) page -> strokes with per-point pen data, highlights, typed text (rmscene)
    renderer.py    # any document (notebooks too) -> PDF or per-page PNG, tablet page order
    pens.py        # per-pen stroke width and opacity from pressure, speed, tilt
    pagetext.py    # typed text layout; where text-anchored ink goes
    templates.py   # lined, grid and dotted page templates, redrawn from their names
  store/           # everything remembered, + cache
    base.py        # Store: every query, for both backends
    sqlite.py, postgres.py  # the backends, chosen by DATABASE_URL
    schema.py      # the tables, migrations, which releases can use them
  tablet/          # the tablet, through its cloud
    cloud.py       # reMarkable cloud client (sync15 blob API, notifications websocket)
    library.py     # every document and folder: lookup by reference, listing, filters
    organise.py    # rename, move, tag, pin, trash, restore
    changes.py     # the change feed: compares the library with the last state, records and serves events
    ink.py         # ink versions, stroke IDs
    strokes.py     # every stroke kept, with when it was first seen; the import of earlier ink
    naming.py      # titles and the doc ID in them
  push/            # the push pipeline: content in, a document on the tablet out
    pusher.py      # Pusher: record, upload, undo; adding pages
    sources.py     # what can be pushed: a Source per kind (markdown, html, url, pdf, rmdoc), options, type detection
    render/        # HTML/MD/URL -> PDF of tall pages (Playwright), cut over 5,000 mm or at page breaks, answer areas
    joinpdf.py     # a PDF's pages joined into tall ones, on request
    addpages.py    # pages added at the end of a document
    uploads.py     # one-time upload URLs, grants in the store (create_upload -> PUT /upload/<token>)
  reading/         # getting things out
    reader.py      # text, page images, ink since a version
    search.py      # by name, tag, folder and text
    textindex.py   # full text of the library, kept up to date by the poller
    transcripts.py # what agents read, kept with the ink it was read from
    recognizer.py  # the interface a recognizer implements, and the HTTP wire format; no model in here
    http_recognizer.py  # the default recognizer: an external service over HTTP (TRANSCRIBER_URL)
    transcribe.py  # the poller-driven process: due pages read, readings stored as transcripts (TRANSCRIBER=module:attr addon)
  bridge.py        # InkBridge: builds and holds the parts above; what every way in uses
  server/          # the ways in over HTTP
    app.py         # the app: routes.py, /upload, /healthz, /readyz, /api/cache, /ui + MCP at /mcp (no auth of its own)
    routes.py      # the HTTP API under /api
    guide.md       # that API for agents, served at /api/guide
    mcp_server.py  # search, read, push, create_upload, update, transcribe, remove, changes
    explorer.py    # read-only view of the cache: rebuilds the library from cached blobs
    files.py       # download names and headers
  web/             # built cache explorer UI (from web/ at the repo root; not in git)
  poller.py        # records changes on cloud websocket notifications (timer fallback), feeds the text index, imports strokes, transcribes ink (TRANSCRIBER_URL / TRANSCRIBER)
  cli.py           # inkbridge push|register|serve|poller
  config.py, errors.py, logs.py
web/               # cache explorer UI: Svelte 5 + Tailwind CSS 4, built by Vite into inkbridge/web
deploy/jsonnet/    # Kubernetes objects as a jsonnet library; VERSION = the release version
```

Imports go one way: `document` and `store` know nothing of each other, `tablet` builds on both, `push`
and `reading` on `tablet` (not on each other), `bridge.py` on those, and the entry points on that.
`tests/test_layers.py` checks it.

## Local setup

```sh
uv sync                          # creates .venv from uv.lock, dev group included
uv run playwright install chromium
uv run inkbridge register <code> # code from my.remarkable.com/device/desktop/connect
cp .env.example .env             # fill in RM_DEVICE_TOKEN
uv run inkbridge push spec.html
uv run inkbridge serve           # the HTTP API and MCP on :8000
uv run inkbridge poller          # the change feed and the text index
uv run pytest                    # SQLite; with TEST_DATABASE_URL (a Postgres URL), Postgres as well
(cd web && npm ci && npm run build)  # the cache explorer UI at /ui/; the tests don't need it
```

Add or bump dependencies with `uv add <pkg>` (or `uv add --dev <pkg>`) and commit `uv.lock`.

Configuration is environment-only; see `inkbridge/config.py` and `.env.example`.
The cloud transport caches index and metadata blobs in the document store (see Deploy; blobs are
immutable, so the cache never goes stale and its rows are safe to delete) and reuses the last listing
while the root hash is unchanged. An idle poll is a single `GET /sync/v4/root`.

The poller does not poll on a timer when it can avoid it. It holds the cloud's notifications
websocket open (`wss://<RM_SYNC_HOST>/notifications/ws/json/1`, override with `RM_NOTIFICATIONS_URL`).
Every sync, including the tablet's, sends a message there, and each message triggers an
observation after a 2 s debounce. A reconnect also triggers one, to catch up on anything missed. While the
socket is up, a safety poll runs every `POLL_FALLBACK_S` (900 s). Without a socket
(`RM_NOTIFICATIONS_URL=off`, or while reconnecting with backoff), it polls every `POLL_INTERVAL_S` (60 s).

### The change feed

`Feed.observe` compares the library with the state stored at the last observation (`doc_state`) and
appends an event per change (`events`), for every document and folder on the tablet. State and events
move forward in one transaction, a compare-and-swap on the root hash, so a restart misses nothing
(it reports the net change) and two observers never record a change twice. Run the poller, or there
are no events. Writes made through the bridge are recognised by the index hash it wrote and marked
`own`. If the tablet changes the same document before the next observation, that event counts as
the user's.

Cursors are sequence numbers that the reader keeps. With `quiet`, nothing younger than that is
reported, and a document's ink events with shorter pauses between them are merged into the last one,
reaching back behind the cursor if need be: what is ready is always a prefix in time, so nothing is
reported twice or lost. Use one `quiet` per cursor.

Events, ink versions and stroke lists are kept `RETENTION_DAYS` (90). A cursor that reaches back
further is answered with `missed`, an ink version with 404. Transcripts, contexts, the text index and
the stored strokes (below) are not pruned.

### Stored strokes: the data model

A `.rm` file carries the order of a page's pen items — each item's ID is `<author>:<counter>`, and the
tablet counts counters up as it writes — but not their time. So the change feed stores every pen item
it first sees, and the time it adds is `at`, the observation the sync arrived in. Items first seen in
one sync share that `at`; their write order within it is the `counter`. The geometry itself stays in the
cloud's `.rm` files; the database adds the ordering and the timing. Stored items are kept for good
(not pruned).

In the store (migration 8), three tables:

- `strokes(rm_uuid, page_id, item_id)` — one row per pen item, primary key `(rm_uuid, page_id, item_id)`:
  `author`, `counter` (the ID split; write order is `ORDER BY counter, author`), `kind` (`stroke` |
  `highlight`), `tool`, `color`, `rgba` (0xRRGGBBAA if the page gives one), `thickness`, `anchor` (the
  text character its group hangs from), `hidden` (1: on a hidden layer), the bounding box `x0..y1`,
  `n_points`, `points` (binary: a `scene.POINT` per sample for a stroke — the tablet's own 14-byte
  layout, x/y float32, speed/width uint16, direction/pressure uint8 — or a `scene.RECT` per rectangle
  for a highlight), `text` (the highlighted text), `ink` (the `.rm` hash it was first seen in),
  `origin` (`sync`: from the change feed, `import`: ink that was already on the tablet, see below),
  `at` (when the bridge first saw it — not pen time), and `removed_at` (when it was seen gone: erased,
  undone, or the document deleted; an undo clears it). The first sighting wins: an item already known
  keeps its `at`. Index: `(rm_uuid, at, counter, author)`. Erasers are left out, as in the renderer.
- `stroke_pages(rm_uuid, page_id)` — the `.rm` hash last recorded of each page (`ink`, `""` for none) and
  when (`recorded_at`); what the importer uses to find pages never recorded.
- `stroke_import(id=1)` — `started_at`, when the import of pre-existing ink began; all of it is dated
  to that.

The importer: the poller works through the library in the background after each poll, one document at a
time (`Strokes.step`), and records the pages the feed never saw change — dated to the import's start
(`origin = "import"`). When the feed changes a page it has not recorded yet, it imports that page's
earlier ink first, so the new items are still told apart from the old.

Over the API the binary is decoded to JSON: `GET /api/docs/{doc}/strokes?since=&page=&removed=&limit=`
(or MCP `read(doc, what="strokes")`) answers `{"uuid", "name", "since", "removed", "count", "strokes": [...]}`
with the rows by first-seen time then write order, each flattened:

```json
{"page": 1, "page_id": "…", "id": "1:102", "kind": "stroke", "origin": "sync",
 "at": "2026-12-06T10:15:30Z", "ink": "<the .rm hash>", "hidden": false,
 "tool": 17, "color": "black", "rgb": [0, 0, 0], "thickness": 1.0,
 "bbox": [404.0, 812.0, 500.0, 830.0], "n_points": 2,
 "points": [[404.0, 812.0, 100, 0, 8, 0], …]}
```

`points` are `[x, y, pressure, speed, width, direction]` per sample, in .rm units, group x-offsets
applied (the same shape the reader's `ink?detail=strokes` gives); a highlight comes with `text` and
`rects` instead. `since` is a time (ISO or epoch seconds) to start from, `page` a number or page ID,
`limit` at most 10,000. Gone items are left out unless `removed=true`, and then come with `removed_at`.

### The text index

The poller indexes the text of every document in the background, newest first: printed text of PDFs
and EPUBs, typed text and highlighted passages. The first run downloads every PDF once (a library of
500 documents was 1.4 GB); after that only what changed. `TEXT_INDEX=off` stops it; PDFs over
`TEXT_INDEX_MAX_MB` (80) are left out. Searches are plain case-insensitive matches of every word on
one page, so they need no database extension. Transcripts are searched with it.

### Logs

Every process (server, poller, CLI) logs one JSON object per line to stderr, shaped for Loki:
lowercase `level` (`debug`, `info`, `warn`, `error`), a constant `msg`, and the variable parts as
flat snake_case fields. A traceback goes into a `stack` field, with `error` and `error_type`.
`LOG_FORMAT=text` prints plain lines instead; `LOG_LEVEL` sets the level (default `INFO`).

```json
{"ts": "…", "level": "info", "logger": "inkbridge.poller", "msg": "notification received", "event": "SyncComplete", "source_device": "remarkable"}
{"ts": "…", "level": "info", "logger": "inkbridge.tablet.changes", "msg": "doc synced", "change": "changed", "kinds": "ink", "rm_uuid": "6ae0…", "doc_name": "Spec", "location": "/Inbox", "strokes_added": 1, "strokes_removed": 1, "pages_changed": 2, "pages": "6f1c…:+0/-1 90ab…:+1/-0"}
{"ts": "…", "level": "info", "logger": "inkbridge.poller", "msg": "poll finished", "trigger": "wake", "events": 1, "new_ink": 1, "blob_fetches": 7, "duration_s": 0.8}
```

`doc synced` describes each document a new cloud root changed, once, from the poller: `change` (`new`,
`gone`, `changed`), `kinds` (the events recorded), `moved_from`/`moved_to`, `renamed_from`, `opened`,
`page_to`, `own`, and for ink the strokes and highlights added and removed, in total and per page in
`pages`. Counting them costs two blob fetches per changed page. In Loki, after your stream selector:
`| json | msg="doc synced" | strokes_added > 0`.

## Things to verify on the device (M0)

These are assumptions the code makes that only the real tablet and cloud can confirm:

- **Tall-page scrolling.** Push a long doc; check that zoom-to-width scrolling works. Uploads set
  `zoomMode: fitToWidth` in `.content`.
- **Stroke mapping.** Ink on a PDF page is at 227 .rm units per inch of the page, at any page size or
  zoom mode (`renderer.PDF_PT_PER_UNIT`), with x = 0 at the page's centre. Measured on documents
  annotated up to November 2026. If strokes land off after a tablet update, compare a highlight's
  rectangle with where its text is in the PDF.
- **Cloud protocol.** `cloud.py` follows the rmapi sync15 flow (`/sync/v4/root`, `/sync/v3/files`,
  generation-checked root swap). Hosts are `RM_AUTH_HOST` / `RM_SYNC_HOST`. If the account uses a
  different schema or host, fix it there.
- **Notifications websocket.** The endpoint (`/notifications/ws/json/1` on the sync host, bearer
  user token) and message shape (`{"message": {"attributes": {"event": "SyncComplete", ...}}}`)
  come from rmapi/rmfakecloud. Annotate a page, then check that the poller logs
  `notification received` with `event` `SyncComplete` within seconds. If it logs `notifications unavailable`, set
  `RM_NOTIFICATIONS_URL` to the right host, or to `off` to go back to plain polling.
- **Adding pages** (`addpages.py`): that the tablet takes a PDF that grew, with the new pages listed in
  `.content` (`cPages` with `idx` and `redir`, or the older `pages`), and a notebook page holding only
  typed text. The formats are copied from the account's own documents, but only tested against a
  fake cloud. What happens to strokes not synced yet is unknown, hence the one-minute rule.
- **Metadata writes**: that the tablet picks up renames, tags and pins written to `.metadata` and
  `.content` (moves and the trash are known to work).
- **Fixtures.** Tests use synthetic `.rm` pages built with rmscene (`tests/rmfixtures.py`).
  Rendering is checked on made-up documents, each with its list of checks, in `tests/render/` (see its
  README): never a real one.

## Deploy (M5)

remarkling ships as a container image plus a jsonnet library that renders its Kubernetes objects.
This repo publishes releases. It deploys nothing itself: a deployment pins a release of the
library and moves the pin when a new release appears.

- **Releases.** `deploy/jsonnet/VERSION` is the release version. Release `vX.Y.Z` publishes the
  image `ghcr.io/derfred/remarkling:X.Y.Z` and a GitHub release, and the library at tag `vX.Y.Z`
  deploys exactly that image. Release images are never overwritten. To cut one, run the
  **Release** workflow with a bump (`patch`/`minor`/`major`), from the GitHub app or website, or
  run `scripts/release.sh [patch|minor|major]` on `main`. Either way, the commit is tested first.
  `pyproject.toml` keeps its own version.
- **CI** (`.github/workflows/ci.yml`) runs the tests and checks the library on every push. It also
  builds `sha-<full sha>` images for trying a commit out. **Clean up images**
  (`.github/workflows/ghcr-cleanup.yml`) deletes them weekly once they are 30 days old; release
  images and `latest` stay. Run it by hand for a dry run.
- **Manifests.** The library in `deploy/jsonnet/` is dependency-free. Vendor it, e.g. with
  jsonnet-bundler (`jb install github.com/derfred/remarkling/deploy/jsonnet@vX.Y.Z`), and render it:

  ```jsonnet
  local remarkling = import 'github.com/derfred/remarkling/deploy/jsonnet/main.libsonnet';
  remarkling.objects(remarkling.config {
    host: 'remarkling.example.com',
    env: { RETENTION_DAYS: '180' },
  })
  ```

  That gives the Deployment and the Service (`<name>.<namespace>`, port 80). Every setting and
  its default is in `deploy/jsonnet/config.libsonnet`. The library renders no Ingress, no
  Namespace, no Secret and no RBAC: the deployment provides those, and decides whether and how
  the Service is exposed (see Access control). `host` is optional: the public hostname, if the
  Service is exposed under one, so `/mcp` accepts it.
- **Credentials** come from the Secret named by `secretName` (default `remarkling-secrets`).
  Every key becomes an env var (`inkbridge/config.py`); `RM_DEVICE_TOKEN` is the one it needs.
  Non-secret settings go in the library's `env`. `MCP_ALLOWED_HOSTS` defaults to `host` (if set) plus the Service's in-cluster names.
  Env is read only at start, so restart the Deployments after a credential changes.
- **Postgres.** By default `DATABASE_URL` comes from the Secret `postgres-app`, key `uri`: what
  CloudNativePG generates for a Cluster named `postgres`. Point `database` at another Secret, or
  set it to `null` for SQLite, which also needs `storage: { persistent: true }`.
- **Files** (`DATA_DIR`): nothing but the SQLite file, if that is the store. Documents are read from
  the cloud as they are asked for.

With Postgres, two Deployments, `<name>` (the server) and `<name>-poller`, that share only the database. Both roll
over: a new version replaces the old one only after it has been ready for 60 s without a break
(`rollout.minReadySeconds`). One that does not start, or crashes soon after, leaves the old one
serving, and after 5 minutes the rollout is marked as failed (`kubectl rollout status`, and Flux with
`wait: true`). Ready means, for the server, that the database answers (`/readyz`), and for the poller
that it opened it and runs. The reMarkable cloud is not part of it, so an outage there blocks nothing.
`/healthz` is liveness only. With SQLite, server and poller are one pod that shares the file, and the
old pod is stopped before the new one starts (`Recreate`).

For about a minute both versions run. The change feed admits one writer, and migrations keep older
releases working (below), so that is safe.

Everything remembered (pushes, events, ink versions, transcripts, contexts, the text index) lives in the
database `DATABASE_URL` names; its tables are created on start:

| `DATABASE_URL`                          | Store                                         |
| --------------------------------------- | --------------------------------------------- |
| unset or empty                          | SQLite at `DATA_DIR/inkbridge.sqlite3`        |
| `sqlite:///relative/path.db`            | SQLite, relative to the working directory     |
| `sqlite:////absolute/path.db`           | SQLite, absolute path (four slashes)          |
| `postgresql://user:pass@host:5432/db`   | Postgres (`postgres://` too; libpq options as query parameters) |

The same store also holds a `cache` table: the cloud transport keeps the root, document index,
metadata and content blobs there, keyed by hash and pruned to what the current root references, so
the server and poller share them and a restart does not refetch the whole library. A SQLite file
must sit on the data volume, so both containers see the same one, and then the volume has to be
persistent. Switching does not migrate existing rows.

Schema changes are migrations: `SCHEMA` in `store/schema.py` is the v0.2.1 baseline, and `MIGRATIONS` is an
append-only list of SQL steps applied in order on start, each once and in its own transaction, with
the count applied kept in `schema_version`. Both backends run the same steps; Postgres under an
advisory lock, SQLite under `BEGIN IMMEDIATE`, so a server and poller starting together don't race. To change the schema, append a step (and update `Doc`/`_COLUMNS`); never
edit one that has shipped.

A release can be rolled back without touching the database: it runs on a newer schema (with a warning)
as long as no step it does not know is in `BREAKING`. So steps only add tables and columns, nullable or
with a default. Anything an older release cannot work with, such as dropping a column it reads, goes in
two releases: one that stops using it, and a later one whose step is listed in `BREAKING`. Releases up
to 0.3.3, and builds before migration 7, do not know this rule and refuse any newer schema.

## Access control

The app does no authentication: whoever can reach it can use every route. Access is the
infrastructure's job, outside this repo, so it can differ per realm and per path into the cluster
(external through whatever exposes the Service, internal through the Service itself):

| Realm   | Paths                                                     | Typical clients                     |
| ------- | --------------------------------------------------------- | ----------------------------------- |
| API     | `/api/` (and `/docs`, `/openapi.json`)                    | agents, scripts, web UI, Shortcuts  |
| MCP     | `/mcp`                                                    | claude.ai connector, in-cluster agents |
| upload  | `/upload/<token>`                                         | agents' shells (`curl -T`), via `create_upload` |
| public  | `/healthz`, `/readyz`, `/`, `/ui/`                                   | probes; the UI's static files (no data) |

Externally, put an auth proxy in front of each realm (e.g. oauth2-proxy via Ingress annotations),
except the upload realm: its URLs carry their own credential, a random token that expires after
`UPLOAD_TTL_S` (15 min) and works for one upload. The store keeps the grant behind it (the
`uploads` table, with the token's SHA-256 only and the doc each upload pushed) so a URL stays
single-use across restarts and containers. So
whatever exposes the app must let `/upload/` through without the API realm's auth (agents' shells
have no browser session): with ingress-nginx, a separate Ingress for the `/upload/` prefix
without the auth annotations; with oauth2-proxy, `--skip-auth-route=^/upload/`. Its body size
limit should allow `UPLOAD_MAX_MB` (50 MB).

`create_upload` builds its URL from the request that reached `/mcp`: `X-Forwarded-Proto`,
`X-Forwarded-Host` and `X-Forwarded-Prefix` if the proxy sets them (ingress-nginx does), else the
`Host` header. An agent connected through the public host gets a public URL, one connected
through the Service a Service URL, so it needs no configuration in or out of the cluster.
`PUBLIC_URL` (the library's optional `publicUrl`) overrides it, for a proxy that rewrites the host
without saying so.
Internally, restrict who can reach the Service (NetworkPolicy, or a mesh for per-path rules).
Without either, the app is open to the internet or to every pod in the cluster.

## iPhone Shortcut (M6)

- **Send to reMarkable**: Show in Share Sheet for URLs and files; POST `https://<host>/api/docs` as a form
  with `url` or `file` (and optional `title`), same credentials. A file is a PDF, HTML, Markdown or
  `.rmdoc`, told apart by its bytes, type and name, and at most `UPLOAD_MAX_MB`. The answer is
  `{doc_id, title, tablet_paths, ...}`.

## Cache explorer

`https://<host>/ui/` is a mobile-first web UI for the cloud blob cache: browse the library as the
last cloud listing saw it (folders, documents, pages, which files are cached, Ink Bridge status),
the raw cache entries by kind (root, index, metadata, content), and cache stats. The page itself
holds no data. It has no login of its own: it relies on the auth proxy in front of the app (see
Access control) and sends its session cookie with every API call. When the session lapses (a 401
or a redirect to the proxy's sign-in) the UI reloads to sign in again. It is read-only and only as fresh as the last poll or push, until you tap the cloud button: that syncs
the cache with the current root, fetching any index, `.metadata` or `.content` blob it lacks. Blobs already cached cost no request.

The UI is a Svelte 5 app styled with Tailwind CSS 4, in `web/`. `npm run build` writes it into
`inkbridge/web/`, which the server serves at `/ui/` (fingerprinted `assets/` cached for good,
`index.html` never); without a build, `/ui/` answers 503. The Docker image builds it in a Node stage.
For UI work, run `inkbridge serve` on :8000 and `npm run dev` in `web/`: Vite serves the app on
http://localhost:5173/ui/ with hot reload and proxies `/api` to the server.

The same data is a REST API:

| Route                           | Returns                                                         |
| ------------------------------- | --------------------------------------------------------------- |
| `/api/cache`                    | counts and bytes by kind, current root, library and health stats |
| `/api/cache/library`            | every document and folder in the cached root (flat; `parent` links them) |
| `/api/cache/library/{uuid}`     | one node: breadcrumbs, metadata, content, its files and whether each is cached |
| `/api/cache/blobs`              | cache entries; `kind`, `q` (key, file or document name), `limit`, `offset` |
| `/api/cache/blobs/{key}`        | one entry decoded: parsed index, JSON or text                   |
| `POST /api/cache/sync`          | sync as above; returns root hash, entries, documents, blobs fetched |

### Downloads

A document's page in the UI downloads its original (PDF or EPUB), any single file from its index,
or the whole document as an `.rmdoc` (a zip with the original, metadata and every page's strokes).
Unlike the rest of the explorer, downloads don't come from the cache. The server fetches them from
the cloud on request, so they work for files marked "not cached". Downloaded files are named after the document, e.g. `Spec.pdf` or `Spec <page>.rm`.

| Route                                | Returns                                                    |
| ------------------------------------ | ---------------------------------------------------------- |
| `/api/docs/{uuid}/files/{name}`      | one file by its index name (`<uuid>.pdf`, `<uuid>/<page>.rm`); 404 if missing |
| `/api/docs/{uuid}/rmdoc`             | the whole document as an `.rmdoc` zip                      |
| `/api/docs/{uuid}/render.pdf`        | the whole document rendered with its ink (see below)       |
| `/api/docs/{uuid}/pages`             | its pages in tablet order: number, page ID, PDF page behind it, ink, size |
| `/api/docs/{uuid}/pages/{n}.png`     | page `n` (1-based, or a page ID) rendered; `width` in pixels (32–4000), `top`/`bottom` in points, `ink`, `since` |

### Rendering

`inkbridge/document/renderer.py` renders a document the way the tablet shows it. Each tablet page
becomes one output page, in tablet order, so pages added or deleted on the tablet come out right.
A page is drawn in layers:

1. **Background**: the original PDF page, or for notebooks and pages added on the tablet, a blank
   page at screen size (3:4, `RM_PAGE_WIDTH_UNITS` wide) that grows to fit ink or text beyond the
   screen. Lined, grid and dotted templates are redrawn from the template's name
   (`templates.py`). Other templates (planners, isometric, ...) stay blank, because their images
   live on the tablet; the UI says so per page.
2. **Typed text** (`pagetext.py`): headings, bold, bullets and checkboxes, laid out with MuPDF's
   HTML engine and sans-serif fonts. Ink drawn next to text is stored relative to a character of
   it; it moves down to that character's line.
3. **Highlights and strokes**: each pen has its own model of width and opacity per segment,
   driven by pressure, speed and tilt (`pens.py`): fineliner uniform, ballpoint and pencil fading
   with lighter pressure, brush and calligraphy pen swelling with pressure and tilt, highlighter
   and shader translucent. Hidden layers are skipped.

Renderings follow the document's index hash, so they are never out of date; files are fetched by
content hash through a small in-memory cache. Documents with many inked pages have only the pages asked for
fetched.

Approximations to check against the tablet (M0):

- **Pens**: the formulas follow rmc (github.com/ricklupton/rmc), not the tablet's own brushes.
  Pencil and brush grain is approximated by opacity.
- **Text**: fonts are not the tablet's, so long paragraphs can wrap differently. Ink anchored to a
  word then follows our line, not the tablet's. The anchor convention (first line's top 88 units
  above the text block's `pos_y`) comes from rmc.
- **Erasers**: eraser strokes are skipped. v6 pages store strokes with the erased parts already
  removed; documents from much older firmware (v5 and earlier) are not readable by rmscene at all.
- **EPUBs**: ink and text are drawn on blank pages, because the tablet lays the book out itself.
- Landscape notebooks render in portrait.

## Claude connector (M7)

Add `https://<host>/mcp` as a custom connector in claude.ai, with whatever credentials your
proxy asks for on `/mcp` (see Access control).
The tablet works best with one tall scrolling page, which the server renders from markdown or
HTML; a PDF keeps its own pages. So the server instructions tell Claude to send the source, never a
PDF made from it: markdown or HTML it holds, or a file on disk through `create_upload`. A PDF goes
only when a PDF is all there is. The instructions are kept to routing; what each option does is in
the tool that takes it. They name no other service: getting content out of one (a Claude Docs doc,
say) is that service's business. (For a Claude Docs doc, its `markdown` export works best: the
`html` export is a bare fragment without CSS.)

Anything big goes around the model instead of through it: a `push` argument passes
through Claude's output, which fails long before a large document is done. An agent with a shell
calls `create_upload(title, kind)` instead and runs the command it returns:

```sh
curl -sS --fail-with-body -T spec.md 'https://<host>/upload/<token>'   # create_upload(..., kind="markdown")
# {"doc_id": "rm-abc123", "title": "Spec", "tablet_paths": ["/Inbox/Spec · rm-abc123"]}
```

`kind` says what is sent: `pdf` (the default), `html`, `markdown` or `rmdoc`. The URL is good for
15 minutes and needs no other credential. Once an upload has gone through, sending to the URL again
returns the same result and pushes nothing, so a client whose connection dropped mid-push just
retries; a failed upload can be retried with it too.

An `rmdoc` is a tablet document as the desktop app or `/api/docs/{uuid}/rmdoc` exports it. It goes
to `/Inbox` unchanged, a notebook's pages and any ink included, as a new copy with its own UUID; its
PDF, if it has one, is stamped with the new doc ID. The push's `ink_version` is that of the ink it
arrives with: read the ink since then for what was written afterwards.

### Pushing

Every way in (MCP `push` and `create_upload`, `POST /api/docs`, `inkbridge push`) runs the same steps
in `Pusher.push`, synchronously, within the request:

1. **Source** (`push/sources.py`): the content as one of `markdown`, `html`, `url`, `pdf` or `rmdoc`,
   declared or detected from the bytes (`%PDF-`; a zip with `.metadata` and `.content`), then the
   content type and file name.
2. **Options**: `ready_selector` (markdown, HTML, URLs) and `layout` (PDFs). Each applies to some
   kinds only, and one given for another kind is refused rather than ignored.
3. **Title**: the one given, else the content's own (the first `#` heading; `<title>`, then
   `<h1>`; the PDF's title; the URL's host and last path segment; the `.rmdoc`'s name), else the
   file name, else "Untitled". An old ` · rm-…` suffix is dropped, so a re-pushed export is not named
   after its old ID.
4. **Prepare**, the one step per kind: render markdown, HTML and URLs to one doc of tall pages (see
   below); add a footer to a PDF, joining its pages first with `layout="tall"`; carry over an
   `.rmdoc`'s files. Its PDF is stamped with the doc ID.
5. **Record** it as `pushing`, **upload** it to `/Inbox` or the folder given, mark it `pushed`. Cloud requests are
   retried on network errors and 5xx. If the upload still fails, the record is
   dropped, so a retry starts clean.

The answer is always `{doc_id, title, tablet_paths, layout, uuid, ink_version}`: `layout` says how the
pages came out (see below), `null` for an `.rmdoc`. `replaces` and `context` are kept with the document,
and so are the boxes of `data-answer` elements (`render.place_areas`), which ink reads report by name. Errors are the same for every route and kind: 415 for a file
that is not the kind it was sent as, 400 for one that is but cannot be used (or an option for a kind
it does not apply to, such as a `ready_selector` for a PDF), 413 for one over `UPLOAD_MAX_MB`,
502 when the reMarkable cloud failed (worth a retry). An upload URL also answers 410 once expired
and 409 while its push is running.

### Long rendered content: more tall pages, and where they break

Markdown, HTML and URLs render to one tall page up to 5,000 mm (a PDF page can be at most 200 in).
Longer content continues on more tall pages **of the same PDF**, so it stays one doc on the tablet
under one doc ID. Each page that starts or ends at a cut gets a 12 mm margin there. Where to cut
(`render.plan_cuts`), from what the page carries:

| in the HTML | effect |
|---|---|
| `break-before: page` / `break-after: page` (CSS), or `data-break="page"` | always a new page here, even when the content is short: an answer key, an appendix |
| `data-break="prefer"` | the best place to continue a long text |
| `h2`, then `h3` | the next best, in that order |
| a gap between top-level blocks | the fallback, so a cut never falls through a line of text |
| `break-inside: avoid`, and every `img`, `svg`, `figure`, `pre`, `tr` | never cut through (unless the block alone is taller than a page) |

A page that has to be cut is cut at the best kind of mark in its second half, the lowest one of that
kind (a `prefer` early on the page does not beat an `h2` near the limit); failing that, at the best
mark anywhere on it; failing that, at the limit. The push response's `layout` reports the pages and
each cut, e.g. `{"layout": "tall", "pages": 2, "cuts": [{"at_mm": 4120, "by": "prefer"}]}`.
Docs pushed before this were split into separate docs; name those by part (`rm-xxxxxx.1`, `.2`).

### Joining a PDF's pages (`layout="tall"`)

A PDF that only exists as a PDF can still go as one tall page: MCP `push(..., layout="tall")`,
`create_upload(..., layout="tall")` (kept with the upload grant), `POST /api/docs` with a
`layout=tall` form field, or `inkbridge push file.pdf --layout tall`. It is opt-in and never
applied unasked (`push/joinpdf.py`):

- Each page is cropped to what it paints, ignoring full-page backgrounds, and the crops are stacked
  on one page as vectors, so text stays text. Blank pages are dropped. Over 14,000 pt (PDF's limit
  is 14,400) the result continues on a second tall page.
- Running headers and footers are cut: a line in the top or bottom 12 % of at least 60 % of the
  pages, at the same height, with numbers masked ("Page 2 of 9"). From three pages up; a title
  that repeats the header's words lower down is kept.
- The pages are kept as they are, with the reason in the response's `layout`, when they differ in
  width, are rotated, or more than a fifth of them paint something without a text layer (a scan).

Meant for one flowing text cut into pages by an export or a print: browser "Save as PDF", Word or
Docs exports. Not for slides, scans, forms or papers whose pages stand on their own; the server
can't tell those apart reliably, which is why the agent decides. A table split across a page break
stays split: the gap below its first half remains, and a header row the export repeated appears
again. For a Claude Docs doc the `markdown` export is still the better path.

The round trip needs no folder moves: Claude keeps the `doc_id` and `ink_version` from the push, the
user annotates the doc wherever it is, and Claude reads the ink since that version. An MCP server
cannot start a turn, so new ink shows when Claude asks (`changes`); an agent with a shell can wait for
it with a background long poll on `/api/changes`.
