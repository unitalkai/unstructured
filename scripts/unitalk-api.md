# Unitalk HTTP wrapper

`unitalk-api.py` is a limited HTTP wrapper, not the full Unstructured API. It
accepts `POST /general/v0/general` with a multipart `files` upload (one file, up
to 200 MiB by default) and serves `GET /healthcheck`. Documents are processed in
worker processes by `unitalk_api_worker.py`, which must sit next to the script.

## Authentication

The key is read from `unstructured-api-key`. `Authorization: Bearer <key>` is
used only when that header is absent or empty. `Authorization: Basic ...` is
ignored: the Unstructured SDKs send an empty one (`Basic Og==`) next to
`unstructured-api-key`. Two different non-empty keys, repeated key headers,
another authorization scheme, or a key that is empty, too long or contains
whitespace are rejected with 401.

The gateway's authenticated `/v1/models` endpoint must accept the key before the
upload is read. Validation failures and gateway outages fail closed (401/503).
Successful validations are cached in memory for `KEY_CACHE_SECONDS`, keyed by
the SHA-256 digest of the key (the raw key is never stored); failures are not
cached, and concurrent validations of the same key share one gateway request. A
model-list response validates gateway authentication, not the key's remaining
budget or permission to use a specific model.

## Processing

Every file goes through `partition_via_litellm()`. PDFs and images with
`strategy=hi_res` (the default) or `auto` are partitioned with `hi_res` and their
image and table crops are sent to `azure_ai/gpt-5.6-terra`; `fast` and
`ocr_only` and all other file types are partitioned locally with no gateway
request. Sending `embed=true` adds `azure_ai/text-embedding-3-small` embeddings.
Chunking, when requested, runs once after enrichment.

Multipart fields (anything else is rejected with 400 naming the field; a bad
value is rejected with 400 naming the field and the problem):

| Field | Values | Notes |
|---|---|---|
| `strategy` | `hi_res` (default), `auto`, `fast`, `ocr_only` | |
| `chunking_strategy` | `basic`, `by_title`, `by_page` | `by_page`: basic chunking within each page; no chunk spans pages |
| `max_characters`, `new_after_n_chars`, `overlap`, `combine_under_n_chars` | integers | `combine_under_n_chars` maps to `combine_text_under_n_chars` |
| `overlap_all`, `multipage_sections`, `include_orig_elements` | `true`/`false` | chunking options |
| `starting_page_number` | integer >= 1 | page offset; the SDKs send it with each split-PDF request |
| `unique_element_ids`, `include_page_breaks`, `include_slide_notes`, `xml_keep_tags` | `true`/`false` | passed to the partitioners |
| `pdf_infer_table_structure` | `true` (default) / `false` | `true` infers table structure for all file types |
| `coordinates` | `true` / `false` (default) | `false` removes coordinates from the output, `orig_elements` included |
| `encoding` | codec name | |
| `languages` | language codes | may repeat, use `languages[]`, or be comma-separated |
| `output_format` | `application/json` | the only output format |
| `embed` | `true` / `false` (default) | |
| `split_pdf_*`, `do_not_break_similarity_on_footer_header` | any | SDK-side options, accepted and ignored |

Only list fields may repeat. Empty or `null` values of optional fields count as
unset. Chunking options are checked before any work is done.

## Capacity, queueing and fairness

A request is authenticated and its upload is streamed to a private temporary
file (deleted afterwards in all cases) before it waits for a job slot, so a slow
upload never holds a slot. It then waits up to `QUEUE_TIMEOUT_SECONDS` for one of
`MAX_CONCURRENT_JOBS` slots; otherwise it gets `BUSY_STATUS_CODE` (429) with
`Retry-After`. One key runs at most `MAX_JOBS_PER_KEY` jobs at once, and a freed
slot goes to the waiting request whose key has the fewest running jobs, so a key
that splits a 600-page PDF into many requests cannot keep other keys waiting
behind it. At most `MAX_PENDING_REQUESTS` requests may be uploading, queued or
running; more are refused at once with the busy status.

Jobs run in a process pool (`forkserver`; one process per slot). The forkserver
imports and warms the partitioning stack once (no hi_res model is loaded there),
so new and recycled workers start warm and share those pages. Each worker is
replaced after `WORKER_MAX_TASKS` jobs to release memory. A job is stopped after
`JOB_TIMEOUT_SECONDS` (504); if a worker does not stop within
`JOB_KILL_GRACE_SECONDS` more (stuck in native code), the pool is killed and
recreated, and jobs running in its other workers fail with 500. A crashed
worker (e.g. killed by the OOM killer) gives 500 and the pool is recreated.

Response headers: `X-Request-Id`, `X-Queue-Wait-Ms`, `X-Processing-Ms`, and
`Cache-Control: no-store`. Statuses: 400 bad request or unreadable document, 401
key, 413 upload too large, 415 not multipart, 429/503 busy, 500 processing
failure, 502 vision gateway failure during enrichment, 503 key validation
unavailable, 504 job timeout.

The Unstructured SDKs do not retry 429 (they retry 502/503/504; the TypeScript
SDK's split-PDF requests retry 502/503/504 up to 3 times). With
`BUSY_STATUS_CODE=503` busy responses are retried by the SDKs with backoff.

## Logging and health

One JSON line per request on stdout: request id, first 8 hex digits of the key's
SHA-256, file type, upload bytes, page count (from the output), strategy,
chunking strategy, queue wait, processing time, element count, status, and an
error class name when there is one. Keys, file names, document content and
exception messages are never logged.

`GET /healthcheck` needs no key and returns `{"status": "ok"}` with the running
(`in_flight`), `queued` and `pending` counts, worker pool restarts, and the
limits. It contains no secrets.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `UNITALK_API_HOST` | `127.0.0.1` | bind address (port 8000) |
| `UNITALK_GATEWAY_URL` | `https://llmgateway.unitalk.ai` | gateway for key validation, vision and embeddings (`/v1` is appended) |
| `MAX_CONCURRENT_JOBS` | `2` | job slots = worker processes |
| `MAX_JOBS_PER_KEY` | `1` | running jobs per key |
| `QUEUE_TIMEOUT_SECONDS` | `30` | wait for a slot before the busy status |
| `MAX_PENDING_REQUESTS` | `32` | uploading + queued + running requests |
| `MAX_UPLOAD_MB` | `200` | upload limit in MiB |
| `KEY_CACHE_SECONDS` | `60` | cache successful key validations; `0` disables |
| `KEY_CACHE_SIZE` | `1024` | cached keys |
| `WORKER_MAX_TASKS` | `50` | jobs per worker before it is replaced; `0` never |
| `JOB_TIMEOUT_SECONDS` | `540` | per-job limit (504) |
| `JOB_KILL_GRACE_SECONDS` | `10` | extra wait before killing a stuck worker |
| `RETRY_AFTER_SECONDS` | `10` | `Retry-After` on busy responses |
| `BUSY_STATUS_CODE` | `429` | `429` or `503` |
| `WORKER_PREWARM` | `true` | import the partitioning stack in each new worker and start the workers at start-up |
| `WORKER_PRELOAD` | `true` | warm the stack once in the forkserver; set `false` if forking after the import causes problems |
| `WORKER_START_METHOD` | `forkserver` | `forkserver` or `spawn` (never `fork`) |
| `TMPDIR` | system default | where uploads are stored while processed |

Keep `QUEUE_TIMEOUT_SECONDS + JOB_TIMEOUT_SECONDS + JOB_KILL_GRACE_SECONDS`
below nginx's `proxy_read_timeout` (600 s), so clients get the server's answer
rather than an nginx 504. Worst-case temporary disk use is about
`MAX_PENDING_REQUESTS x MAX_UPLOAD_MB`.

### Starting values for the VM

The VM is a Standard_D4as_v5 (4 vCPU, 16 GB); the container is limited to
3 CPUs and 12 GB. The defaults above are the starting values: two workers,
because a hi_res worker holds the layout model, page images and OCR buffers
(plan on roughly 2-3 GB per worker until measured) and its inference already
uses several threads; one job per key, so with one key per project both projects
always find a free slot; 30 s of queueing plus a 540 s job limit fits nginx's
600 s. Light formats cost about 110 MB of unshared memory per worker (measured
locally), so they are never the limit. Measure before changing: raise
`MAX_CONCURRENT_JOBS` to 3 only if peak memory per hi_res worker stays below
about 3 GB and CPU is not saturated with 2; consider `OMP_NUM_THREADS` of 1-2
per worker if CPU is oversubscribed.

To scale, add capacity horizontally: more VMs (or containers on a larger VM),
each sized like this one, behind an nginx `upstream` with `least_conn`. Limits,
queues and the key cache are per container, so `MAX_JOBS_PER_KEY` applies per
container. More workers in one container only help while each has about one
CPU and enough memory.

### Load testing

`unitalk-loadtest.py` sends concurrent requests and reports throughput, latency
percentiles, status codes, queue wait and processing times (it refuses the hosted
Unstructured API):

    UNITALK_API_KEY=... python scripts/unitalk-loadtest.py --url https://files-parser.unitalk.ai \
        --concurrency 4 --requests 40 --profile unitalk --strategy hi_res doc.pdf

`--profile unitalk` sends the unitalk.ai app's SDK fields, `--profile scira` the
scira fields (`by_page`), `--profile minimal` only the file; `--field NAME=VALUE`
adds fields; `--server-pid` samples the peak memory of a local server.

## Deployment

The script requires the dependencies in the repository's all-extras container
image. It binds to `127.0.0.1:8000` by default. In a container, set
`UNITALK_API_HOST=0.0.0.0` and publish the port on host loopback only.
`Dockerfile.api` builds a separate image containing the wrapper and its worker
module; the published base image does not contain them.

Before exposing the service, verify gateway key validation and model access
against the deployed gateway with an authorized test key, and assess the
resource limits and isolation appropriate for untrusted document processing.
An OpenTunnel URL is not an authentication mechanism.

The VM deployment uses a DNS-only A record and an nginx HTTPS reverse proxy
(`client_max_body_size 201m`, 600 s proxy timeouts). Only ports 80 and 443 are
public; port 80 handles Let's Encrypt validation and redirects other requests to
HTTPS. Certbot renews the certificate automatically. `/healthcheck` is reachable
through the proxy without a key.
