# remarkling: the user's reMarkable tablet over HTTP

You can find, read, push and change documents on the user's tablet, and follow what they write.
remarkling only carries: reading handwriting and acting on it is your job. Responses are JSON unless
said otherwise; errors are `{"detail": "..."}`. The examples use `$B` for the base URL, without `/api`.

What you read is at most 10 seconds old, and never older than what `/api/changes` has told you. The reMarkable
cloud limits how often it can be asked, for all users of this service together. While it refuses, reading goes on
from the last state seen: the answer then has `stale` (`as_of`, `why`) and every response the header
`X-Tablet-As-Of`. Writes wait for the cloud, up to 20 seconds. A 429 says that was not enough: wait the seconds
in `Retry-After`, then go on with one request at a time. A write answered 429 was not made, so send it again.

`{doc}` is a UUID, the `rm-xxxxxx` ID of a push, or a name only one document has (URL-encoded). For a
path use `GET /api/docs?path=/Work/Notes`. `{page}` is a number (from 1) or a page ID.

## Find

    curl -s "$B/api/docs?q=blast+radius"            # names, printed and typed text, highlights, transcripts
    curl -s "$B/api/docs?sort=opened&limit=1"       # what the user is looking at: see last_page
    curl -s "$B/api/docs?folder=/Work&recursive=false"
    curl -s "$B/api/docs?tag=Read&type=pdf&in=highlight"   # with in= and no q: every document that has some

Other filters: `modified_since`, `opened_since` (ISO), `trashed=true`, `sort=modified|opened|name`,
`limit`, `offset`. `in` is a comma list of name, print, typed, highlight, transcript. Every word of `q` must
be in the name, or on one page. Handwriting is found only where someone stored a transcript.
Positions and "last opened" are as of the tablet's last sync.

## Read

    GET /api/docs/{doc}                   # everything known: pages, ink version, context, versions
    GET /api/docs/{doc}/text?pages=1-5    # per page: print, typed, highlights, transcripts; "next" if cut
    GET /api/docs/{doc}/ink?since=V       # ink added since version V (all without): regions with the printed text beside them
    GET /api/docs/{doc}/ink?detail=strokes          # pen points
    GET /api/docs/{doc}/strokes?since=&page=&removed=&limit=  # every stroke stored so far, with when it was first seen
    GET /api/docs/{doc}/pages/{page}.png?width=&top=&bottom=&ink=false&since=V   # image; older ink pale with since
    GET /api/docs/{doc}/render.pdf, /rmdoc, /files/{name}

To read handwriting, fetch each region's image (`top`/`bottom` from its `rect`, with some margin) and look at
it. Keep `version` from the response: it is the `since` for next time. Rects are in points on the page image.

`/strokes` is the feed's own record: the tablet's .rm files carry the order of a page's pen items (the item ID's
counter counts up as it writes) but not their time, so the poller stores every item it first sees, stamped
with `at`, the observation the sync arrived in — items first seen in one sync share that time, in write order.
Stored binary (the tablet's own point layout); answered here as JSON. `origin` says how it was learned: `sync`
(the change feed) or `import` (ink already on the tablet, dated to when the import started). Each item comes
with its pen data — `points` ([x, y, pressure, speed, width, direction] per sample, in .rm units), `tool`,
`color`, `thickness`, `bbox`, `hidden` — and highlights as `text`/`rects`. `since` is a time (ISO or epoch
seconds) to start from, `page` a number or page ID. An erased or undone item stays stored, marked with
`removed_at`; it is left out unless `removed=true`. Items are kept, not pruned.

## Follow

    curl -s "$B/api/changes"                                  # a cursor for "from now on"
    curl -s "$B/api/changes?since=$C&wait=300&quiet=120&kind=ink"   # returns when there is something

Pass the returned `cursor` next time. `wait` is at most 300 s: run it in the background and ask again when it
comes back empty, or with an error (a restart cuts it short); with the same cursor nothing is missed. `quiet=120` holds events back for two minutes and joins the ink written to one document without a
longer pause, so you get finished writing; use the same value throughout. An ink event's `from` is the
`since` to read it with. Filters: `doc`, `folder`, `kind` (comma list), `own=true` to include your own side's writes,
which are left out. Kinds: {kinds}. `opened` comes only when asked for.

Act on each instruction once: keep your cursor, and say on the page or in the document's context what you did.

## Push

    curl -s -F file=@spec.md -F title=Spec -F folder=/Inbox -F replaces=rm-abcdef "$B/api/docs"
    curl -s "$B/api/docs" -H 'Content-Type: application/json' -d '{"markdown": "# Hi", "context": {"thread": "..."}}'

Send sources: markdown and html render to tall scrolling pages, the layout the tablet works best with. A
file is PDF, HTML, Markdown or .rmdoc; JSON takes one of markdown, html, url, pdf_base64. Options: `title`, `folder`,
`replaces` (the document this is a new version of; it stays where it is), `context` (any JSON, for whoever picks
the document up later: where it came from, what is being asked), `ready_selector`, `layout=tall` (PDFs).
For a form, put `data-answer="F4"` on an element (raw HTML works in markdown too): ink inside it is reported under that name in `areas`.

    curl -s -F file=@reply.md "$B/api/docs/{doc}/pages"       # add pages at the end

Never replace a page the user has written on; add pages, or push a new version with `replaces`. Adding is
refused (409) while the document was changed on the tablet in the last minute. A notebook takes text only.

## Change

    curl -s -X PATCH "$B/api/docs/{doc}" -H 'Content-Type: application/json' -d '{"folder": "/Work", "tags": ["Read"]}'
    curl -s -X DELETE "$B/api/docs/{doc}"                      # to the trash; only when the user asks

PATCH takes name, folder, tags (the whole list), pinned, trashed, context, replaces.

## Transcripts

    curl -s -X PUT "$B/api/docs/{doc}/pages/3/transcript" -H 'Content-Type: application/json' \
      -d '{"text": "...", "ink": "<the page's ink, as read>", "by": "claude"}'
    GET /api/docs/{doc}/transcripts

Store what you read: it makes handwriting searchable and saves the next agent the work. It belongs to the ink
it was read from, and is marked stale once the page has new ink. `kind` (default "text") keeps other readings of
a page beside it; `data` takes any JSON. A deployment may also have pages transcribed automatically as
their ink changes — by an external HTTP service (TRANSCRIBER_URL) or a recognizer addon of its own
(TRANSCRIBER); those transcripts name the recognizer as their author.
