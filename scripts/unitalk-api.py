"""Small, gateway-authenticated HTTP interface for the Unitalk container.

This is not a complete implementation of the Unstructured hosted API. See `unitalk-api.md`.
"""

from __future__ import annotations

import asyncio
import codecs
import collections
import contextlib
import functools
import hashlib
import json
import logging
import multiprocessing
import os
import re
import sys
import tempfile
import time
import uuid
from concurrent.futures import Executor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Callable
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web

# -- the worker module sits next to this script; the process pool imports it by name, so the
# -- directory must be importable here and in the workers (which inherit `sys.path`).
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import unitalk_api_worker as worker  # noqa: E402

MIB = 1024 * 1024
MAX_KEY_LENGTH = 2048
MAX_FIELD_BYTES = 8192
MAX_FIELDS = 100
MULTIPART_OVERHEAD = MIB
LOG = logging.getLogger("unitalk-api")


# ================================================================================================
# Settings
# ================================================================================================


def _env_number(name: str, default: float, minimum: float, cast: Callable = int) -> Any:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return cast(default)
    try:
        value = cast(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a number, got {raw!r}.") from None
    if value < minimum:
        raise SystemExit(f"{name} must be at least {minimum}, got {raw!r}.")
    return value


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SystemExit(f"{name} must be true or false, got {raw!r}.")


def _gateway_from_env() -> str:
    gateway = os.environ.get("UNITALK_GATEWAY_URL", "").strip() or "https://llmgateway.unitalk.ai"
    url = urlsplit(gateway)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise SystemExit("UNITALK_GATEWAY_URL must be an HTTP(S) URL without credentials or query.")
    return gateway.rstrip("/")


@dataclass(frozen=True)
class Settings:
    """Tuning knobs; each has an environment variable, documented in `unitalk-api.md`."""

    gateway: str = "https://llmgateway.unitalk.ai"
    max_concurrent_jobs: int = 2
    max_jobs_per_key: int = 1
    queue_timeout: float = 30.0
    max_pending_requests: int = 32
    max_upload: int = 200 * MIB
    key_cache_seconds: float = 60.0
    key_cache_size: int = 1024
    worker_max_tasks: int = 50
    job_timeout: float = 540.0
    job_kill_grace: float = 10.0
    retry_after: int = 10
    busy_status: int = 429
    prewarm: bool = True
    preload: bool = True
    start_method: str = "forkserver"

    @classmethod
    def from_env(cls) -> Settings:
        busy_status = _env_number("BUSY_STATUS_CODE", 429, 0)
        if busy_status not in (429, 503):
            raise SystemExit("BUSY_STATUS_CODE must be 429 or 503.")
        start_method = os.environ.get("WORKER_START_METHOD", "").strip() or "forkserver"
        if start_method not in multiprocessing.get_all_start_methods() or start_method == "fork":
            raise SystemExit("WORKER_START_METHOD must be forkserver or spawn.")
        return cls(
            gateway=_gateway_from_env(),
            max_concurrent_jobs=_env_number("MAX_CONCURRENT_JOBS", 2, 1),
            max_jobs_per_key=_env_number("MAX_JOBS_PER_KEY", 1, 1),
            queue_timeout=_env_number("QUEUE_TIMEOUT_SECONDS", 30, 0, float),
            max_pending_requests=_env_number("MAX_PENDING_REQUESTS", 32, 1),
            max_upload=int(_env_number("MAX_UPLOAD_MB", 200, 0.001, float) * MIB),
            key_cache_seconds=_env_number("KEY_CACHE_SECONDS", 60, 0, float),
            key_cache_size=_env_number("KEY_CACHE_SIZE", 1024, 1),
            worker_max_tasks=_env_number("WORKER_MAX_TASKS", 50, 0),
            job_timeout=_env_number("JOB_TIMEOUT_SECONDS", 540, 1, float),
            job_kill_grace=_env_number("JOB_KILL_GRACE_SECONDS", 10, 0, float),
            retry_after=_env_number("RETRY_AFTER_SECONDS", 10, 1),
            busy_status=busy_status,
            prewarm=_env_flag("WORKER_PREWARM", True),
            preload=_env_flag("WORKER_PRELOAD", True),
            start_method=start_method,
        )


# ================================================================================================
# Authentication
# ================================================================================================


def client_key(request: web.Request) -> str | None:
    """Return the single API key of `request`, or None when it is missing or ambiguous.

    The key comes from `unstructured-api-key`; `Authorization: Bearer` is used only when that
    header is absent or empty. `Authorization: Basic` is ignored: the Unstructured SDKs send an
    empty one alongside `unstructured-api-key`. Two different non-empty keys are rejected.
    """
    header_keys = request.headers.getall("unstructured-api-key", [])
    bearer_keys = []
    for authorization in request.headers.getall("Authorization", []):
        scheme, _, credentials = authorization.strip().partition(" ")
        if scheme.lower() == "bearer":
            bearer_keys.append(credentials)
        elif scheme.lower() != "basic":
            return None
    if len(header_keys) > 1 or len(bearer_keys) > 1:
        return None
    header_key = header_keys[0].strip() if header_keys else ""
    bearer_key = bearer_keys[0].strip() if bearer_keys else ""
    if header_key and bearer_key and header_key != bearer_key:
        return None
    key = header_key or bearer_key
    if not key or len(key) > MAX_KEY_LENGTH or any(c.isspace() for c in key):
        return None
    return key


async def validate_key(key: str, gateway: str) -> int:
    """Accept a key only when the gateway returns an authenticated model list."""
    try:
        timeout = ClientTimeout(total=10)
        async with ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.get(
                f"{gateway}/v1/models",
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status in (401, 403):
                    return 401
                if response.status != 200:
                    return 503
                if response.content_length is not None and response.content_length > 65536:
                    return 503
                payload = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    payload.extend(chunk)
                    if len(payload) > 65536:
                        return 503
                data = json.loads(payload)
                if (
                    not isinstance(data, dict)
                    or data.get("object") != "list"
                    or not isinstance(data.get("data"), list)
                ):
                    return 503
                return 200
    except (ClientError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
        return 503


class KeyCache:
    """Remembers successful validations for a short time, keyed by the key's SHA-256 digest.

    Raw keys are never stored. Failures are not cached. Concurrent validations of the same key
    share one gateway request.
    """

    def __init__(self, gateway: str, ttl: float, size: int) -> None:
        self._gateway = gateway
        self._ttl = ttl
        self._size = size
        self._valid_until: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._pending: dict[str, asyncio.Future[int]] = {}

    def __len__(self) -> int:
        return len(self._valid_until)

    async def check(self, key: str, digest: str) -> int:
        expires = self._valid_until.get(digest)
        if expires is not None:
            if expires > time.monotonic():
                self._valid_until.move_to_end(digest)
                return 200
            del self._valid_until[digest]
        pending = self._pending.get(digest)
        if pending is None:
            pending = asyncio.ensure_future(validate_key(key, self._gateway))
            self._pending[digest] = pending
            pending.add_done_callback(lambda _: self._pending.pop(digest, None))
        status = await asyncio.shield(pending)
        if status == 200 and self._ttl > 0:
            self._valid_until[digest] = time.monotonic() + self._ttl
            self._valid_until.move_to_end(digest)
            while len(self._valid_until) > self._size:
                self._valid_until.popitem(last=False)
        return status


# ================================================================================================
# Request parameters
# ================================================================================================


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


STRATEGIES = ("hi_res", "auto", "fast", "ocr_only")
CHUNKING_STRATEGIES = ("basic", "by_title", "by_page")
# -- form field -> (partition_via_litellm keyword, minimum value) --
INT_FIELDS = {
    "max_characters": ("max_characters", 1),
    "new_after_n_chars": ("new_after_n_chars", 0),
    "overlap": ("overlap", 0),
    "combine_under_n_chars": ("combine_text_under_n_chars", 0),
    "starting_page_number": ("starting_page_number", 1),
}
MAX_INT = 100_000_000
# -- passed through unchanged; each is a keyword of the chunkers or of the partitioners --
BOOL_FIELDS = (
    "overlap_all",
    "multipage_sections",
    "include_orig_elements",
    "unique_element_ids",
    "include_page_breaks",
    "include_slide_notes",
    "xml_keep_tags",
)
CHUNKING_KWARGS = frozenset(
    (
        "max_characters",
        "new_after_n_chars",
        "overlap",
        "combine_text_under_n_chars",
        "overlap_all",
        "multipage_sections",
        "include_orig_elements",
    )
)
# -- sent by the Python SDK by default; it only applies to a chunking strategy not offered here --
IGNORED_BOOL_FIELDS = ("do_not_break_similarity_on_footer_header",)
# -- list fields: may repeat, may use the `name[]` form, and may hold comma-separated values --
LIST_FIELDS = ("languages", "split_pdf_page_range")
NULLABLE = ("", "null")
MAX_LANGUAGES = 16
LANGUAGE = re.compile(r"[A-Za-z0-9_+-]{1,32}")


@dataclass
class Job:
    """A validated request: where the upload is, and what to do with it."""

    path: str | None = None
    filename: str | None = None
    size: int = 0
    embed: bool = False
    coordinates: bool = False
    infer_tables: bool = True
    options: dict[str, Any] = field(default_factory=dict)


def _field_label(name: str) -> str:
    return "".join(c for c in name[:64] if c.isprintable()) or "(unnamed)"


def _parse_bool(name: str, value: str) -> bool:
    lowered = value.lower()
    if lowered not in ("true", "false"):
        raise BadRequest(f"{name} must be true or false.")
    return lowered == "true"


def _parse_int(name: str, value: str, minimum: int) -> int:
    if not re.fullmatch(r"-?[0-9]{1,12}", value):
        raise BadRequest(f"{name} must be an integer.")
    number = int(value)
    if number < minimum or number > MAX_INT:
        raise BadRequest(f"{name} must be between {minimum} and {MAX_INT}.")
    return number


def apply_field(job: Job, name: str, value: str, seen: set[str]) -> None:
    """Validate one non-file form field and record its effect on `job`."""
    base = name.removesuffix("[]")
    if base != name and base not in LIST_FIELDS:
        raise BadRequest(f"Unsupported multipart field: {_field_label(name)}.")
    if base in seen and base not in LIST_FIELDS:
        raise BadRequest(f"Duplicate multipart field: {_field_label(base)}.")
    seen.add(base)
    options = job.options

    if base.startswith("split_pdf_"):
        return  # -- client-side SDK options: the SDK splits PDFs before sending them --
    if base == "strategy":
        if value not in STRATEGIES:
            raise BadRequest(f"strategy must be one of {', '.join(STRATEGIES)}.")
        options["strategy"] = value
    elif base == "chunking_strategy":
        if value in NULLABLE:
            return
        if value not in CHUNKING_STRATEGIES:
            raise BadRequest(f"chunking_strategy must be one of {', '.join(CHUNKING_STRATEGIES)}.")
        options["chunking_strategy"] = value
    elif base in INT_FIELDS:
        if value in NULLABLE:
            return
        keyword, minimum = INT_FIELDS[base]
        options[keyword] = _parse_int(base, value, minimum)
    elif base in BOOL_FIELDS:
        if value in NULLABLE:
            return
        options[base] = _parse_bool(base, value)
    elif base == "coordinates":
        job.coordinates = _parse_bool(base, value)
    elif base == "embed":
        job.embed = _parse_bool(base, value)
    elif base == "pdf_infer_table_structure":
        job.infer_tables = _parse_bool(base, value)
    elif base in IGNORED_BOOL_FIELDS:
        _parse_bool(base, value)
    elif base == "output_format":
        if value != "application/json":
            raise BadRequest("output_format must be application/json.")
    elif base == "encoding":
        if value in NULLABLE:
            return
        try:
            codecs.lookup(value)
        except LookupError:
            raise BadRequest("encoding is not a known character encoding.") from None
        options["encoding"] = value
    elif base == "languages":
        # -- the TypeScript SDK joins a list with commas; the Python SDK repeats `languages[]` --
        languages = options.setdefault("languages", [])
        for language in (part.strip() for part in value.split(",")):
            if not language:
                continue
            if not LANGUAGE.fullmatch(language):
                raise BadRequest("languages must contain language codes such as eng or deu.")
            languages.append(language)
        if len(languages) > MAX_LANGUAGES:
            raise BadRequest(f"languages accepts at most {MAX_LANGUAGES} values.")
    else:
        raise BadRequest(f"Unsupported multipart field: {_field_label(name)}.")


def finish_options(job: Job) -> None:
    """Apply defaults and check option combinations once all fields are read."""
    options = job.options
    options.setdefault("strategy", "hi_res")
    if job.infer_tables:
        # -- `pdf_infer_table_structure=true` (the SDK default) infers table structure for every
        # -- file type, PDFs and images included; `false` keeps the library default, which skips
        # -- PDFs and images. Passed as `skip_infer_table_types`, the non-deprecated option.
        options["skip_infer_table_types"] = []
    if "languages" in options and not options["languages"]:
        del options["languages"]
    chunking_strategy = options.get("chunking_strategy")
    if chunking_strategy is not None:
        from unstructured.chunking.dispatch import chunk

        # -- dry run on no elements, as partition_via_litellm() does; it names the bad option --
        try:
            chunk(
                [],
                "basic" if chunking_strategy == "by_page" else chunking_strategy,
                **{k: v for k, v in options.items() if k in CHUNKING_KWARGS},
            )
        except ValueError as exc:
            raise BadRequest(f"Invalid chunking options: {exc}") from None


def _safe_filename(raw: str) -> str:
    filename = PurePath(raw.replace("\\", "/")).name[:255]
    if not filename or filename in (".", "..") or not filename.isprintable():
        raise BadRequest("Invalid file name.")
    return filename


async def read_form(request: web.Request, job: Job, max_upload: int) -> None:
    """Stream the multipart body: the upload to a temporary file, the fields into `job`."""
    reader = await request.multipart()
    seen: set[str] = set()
    fields = 0
    while part := await reader.next():
        fields += 1
        if fields > MAX_FIELDS:
            raise BadRequest("Too many multipart fields.")
        if not part.name:
            raise BadRequest("Unnamed multipart field.")
        if part.name == "files":
            if job.path is not None:
                raise BadRequest("Only one file per request is supported.")
            if not part.filename:
                raise BadRequest("A file name is required.")
            job.filename = _safe_filename(part.filename)
            # -- mkstemp creates the file with mode 0600; the caller deletes it in all cases --
            fd, job.path = tempfile.mkstemp(prefix="unitalk-")
            with os.fdopen(fd, "wb") as upload:
                while chunk := await part.read_chunk(256 * 1024):
                    job.size += len(chunk)
                    if job.size > max_upload:
                        raise BadRequest("Upload is too large.", status=413)
                    upload.write(chunk)
            continue
        value = await part.read_chunk(MAX_FIELD_BYTES)
        if not part.at_eof():
            raise BadRequest(f"{_field_label(part.name)} is too long.")
        try:
            text = value.decode("utf-8").strip()
        except UnicodeDecodeError:
            raise BadRequest(f"{_field_label(part.name)} must be UTF-8 text.") from None
        apply_field(job, part.name, text, seen)
    if job.path is None:
        raise BadRequest("The files field is required.")
    finish_options(job)


# ================================================================================================
# Scheduling and worker processes
# ================================================================================================


class Scheduler:
    """Counting semaphore for job slots, with a per-key limit and fair ordering.

    A freed slot goes to the waiting request whose key has the fewest running jobs (oldest first
    among equals), so a key with many queued requests cannot keep other keys waiting behind it.
    """

    def __init__(self, slots: int, per_key: int) -> None:
        self.slots = slots
        self.per_key = per_key
        self.running = 0
        self._by_key: collections.Counter[str] = collections.Counter()
        self._waiters: list[tuple[str, asyncio.Future[None]]] = []

    @property
    def queued(self) -> int:
        return len(self._waiters)

    async def acquire(self, owner: str, timeout: float) -> bool:
        """Wait up to `timeout` seconds for a slot; True when one was granted."""
        waiter = (owner, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        self._dispatch()
        granted = waiter[1]
        try:
            async with asyncio.timeout(timeout):
                await granted
            return True
        except TimeoutError:
            return granted.done() and not granted.cancelled()
        except asyncio.CancelledError:
            if granted.done() and not granted.cancelled():
                self.release(owner)
            raise
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

    def release(self, owner: str) -> None:
        self.running -= 1
        self._by_key[owner] -= 1
        if self._by_key[owner] <= 0:
            del self._by_key[owner]
        self._dispatch()

    def _dispatch(self) -> None:
        while self.running < self.slots:
            best = None
            for waiter in self._waiters:
                owner, granted = waiter
                if granted.done() or self._by_key[owner] >= self.per_key:
                    continue
                if best is None or self._by_key[owner] < self._by_key[best[0]]:
                    best = waiter
            if best is None:
                return
            self._waiters.remove(best)
            self.running += 1
            self._by_key[best[0]] += 1
            best[1].set_result(None)


class WorkerCrashed(Exception):
    pass


class WorkerTimeout(Exception):
    pass


def process_pool(settings: Settings) -> ProcessPoolExecutor:
    context = multiprocessing.get_context(settings.start_method)
    if settings.start_method == "forkserver" and settings.preload:
        # -- the forkserver imports and warms up the partitioning stack once and forks every worker
        # -- from it, so new and recycled workers start warm in milliseconds and share those pages
        # -- (see `unitalk_api_worker.warm_up`).
        # -- the forkserver inherits this environment when it starts; it does not apply the
        # -- parent's `sys.path` to its own imports, so the worker module's directory goes on
        # -- PYTHONPATH.
        os.environ["UNITALK_FORKSERVER_PRELOAD"] = "1"
        python_path = os.environ.get("PYTHONPATH", "").split(os.pathsep)
        if _SCRIPTS_DIR not in python_path:
            os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [_SCRIPTS_DIR, *python_path]))
        context.set_forkserver_preload(["unitalk_api_worker"])
    return ProcessPoolExecutor(
        max_workers=settings.max_concurrent_jobs,
        mp_context=context,
        initializer=worker.warm_up,
        initargs=(settings.prewarm,),
        max_tasks_per_child=settings.worker_max_tasks or None,
    )


class WorkerPool:
    """Runs jobs in an executor and replaces the executor when a worker dies or hangs."""

    def __init__(self, factory: Callable[[], Executor], size: int, prewarm: bool) -> None:
        self._factory = factory
        self._size = size
        self._prewarm = prewarm
        self._executor = factory()
        self.restarts = 0

    def warm(self) -> None:
        """Start every worker now, so the first requests do not pay for process start-up."""
        if self._prewarm:
            for _ in range(self._size):
                self._executor.submit(worker.ping)

    async def run(self, fn: Callable[..., Any], *args: Any, timeout: float, **kwargs: Any) -> Any:
        executor = self._executor
        try:
            future = executor.submit(functools.partial(fn, *args, **kwargs))
        except (BrokenProcessPool, RuntimeError):
            self._replace(executor)
            raise WorkerCrashed from None
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout)
        except asyncio.TimeoutError:
            # -- the worker ignored its own time limit (e.g. stuck in native code): kill it. Jobs
            # -- running in the other workers of this executor fail and are reported as crashed.
            self._replace(executor)
            raise WorkerTimeout from None
        except BrokenProcessPool:
            self._replace(executor)
            raise WorkerCrashed from None

    def _replace(self, executor: Executor) -> None:
        if executor is not self._executor:
            return  # -- already replaced for another request --
        self.restarts += 1
        self._executor = self._factory()
        self._kill(executor)
        self.warm()

    @staticmethod
    def _kill(executor: Executor) -> None:
        for process in list((getattr(executor, "_processes", None) or {}).values()):
            with contextlib.suppress(Exception):
                process.kill()
        executor.shutdown(wait=False, cancel_futures=True)

    def close(self) -> None:
        self._kill(self._executor)


# ================================================================================================
# HTTP
# ================================================================================================

SETTINGS = web.AppKey("settings", Settings)
KEYS = web.AppKey("keys", KeyCache)
SCHEDULER = web.AppKey("scheduler", Scheduler)
POOL = web.AppKey("pool", WorkerPool)
STATE = web.AppKey("state", dict)


def error(
    status: int, message: str, request_id: str, headers: dict[str, str] | None = None
) -> web.Response:
    return web.json_response(
        {"error": message},
        status=status,
        headers={"Cache-Control": "no-store", "X-Request-Id": request_id, **(headers or {})},
    )


def _busy(settings: Settings, request_id: str, message: str) -> web.Response:
    headers = {"Retry-After": str(settings.retry_after)}
    return error(settings.busy_status, message, request_id, headers)


def _ms(seconds: float) -> int:
    return round(seconds * 1000)


async def partition_request(request: web.Request) -> web.Response:
    started = time.monotonic()
    request_id = uuid.uuid4().hex[:16]
    log: dict[str, Any] = {"event": "partition", "request_id": request_id}
    try:
        response = await _partition(request, request.app[SETTINGS], request_id, log)
    except Exception as exc:
        log["error"] = type(exc).__name__
        response = error(500, "Document processing failed.", request_id)
    log["status"] = response.status
    log["total_ms"] = _ms(time.monotonic() - started)
    # -- one line per request; never the key, the file name, or document content --
    LOG.info(json.dumps(log, separators=(",", ":")))
    return response


async def _partition(
    request: web.Request, settings: Settings, request_id: str, log: dict[str, Any]
) -> web.Response:
    app = request.app
    key = client_key(request)
    if key is None:
        return error(401, "A single API key is required.", request_id)
    digest = hashlib.sha256(key.encode()).hexdigest()
    log["key"] = digest[:8]
    status = await app[KEYS].check(key, digest)
    if status != 200:
        message = "Invalid API key." if status == 401 else "Key validation unavailable."
        return error(status, message, request_id)
    if request.content_type != "multipart/form-data":
        return error(415, "Expected multipart/form-data.", request_id)
    if (
        request.content_length is not None
        and request.content_length > settings.max_upload + MULTIPART_OVERHEAD
    ):
        return error(413, "Upload is too large.", request_id)

    state = app[STATE]
    if state["pending"] >= settings.max_pending_requests:
        return _busy(settings, request_id, "The service is busy; retry later.")
    state["pending"] += 1
    job = Job()
    try:
        # -- the upload is read before waiting for a slot, so a slow upload never holds one --
        try:
            await read_form(request, job, settings.max_upload)
        except BadRequest as exc:
            return error(exc.status, str(exc), request_id)
        log.update(
            upload_bytes=job.size,
            strategy=job.options["strategy"],
            chunking_strategy=job.options.get("chunking_strategy"),
        )

        scheduler = app[SCHEDULER]
        queued = time.monotonic()
        acquired = await scheduler.acquire(digest, settings.queue_timeout)
        queue_wait_ms = log["queue_wait_ms"] = _ms(time.monotonic() - queued)
        if not acquired:
            return _busy(settings, request_id, "The service is busy; retry later.")
        try:
            if request.transport is None or request.transport.is_closing():
                log["error"] = "ClientGone"
                return error(499, "Client closed the request.", request_id)
            return await _run(request, settings, job, key, request_id, queue_wait_ms, log)
        finally:
            scheduler.release(digest)
    finally:
        state["pending"] -= 1
        if job.path is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(job.path)


async def _run(
    request: web.Request,
    settings: Settings,
    job: Job,
    key: str,
    request_id: str,
    queue_wait_ms: int,
    log: dict[str, Any],
) -> web.Response:
    from unstructured.gateway.litellm import LiteLLMError

    started = time.monotonic()
    try:
        result = await request.app[POOL].run(
            worker.run_job,
            job.path,
            job.filename,
            key,
            job.options,
            base_url=f"{settings.gateway}/v1",
            embed=job.embed,
            coordinates=job.coordinates,
            time_limit=settings.job_timeout,
            timeout=settings.job_timeout + settings.job_kill_grace,
        )
    except (worker.JobTimeout, WorkerTimeout) as exc:
        log["error"] = type(exc).__name__
        return error(504, "Document processing timed out.", request_id)
    except WorkerCrashed as exc:
        log["error"] = type(exc).__name__
        return error(500, "Document processing failed.", request_id)
    except LiteLLMError as exc:
        log["error"] = type(exc).__name__
        return error(502, "The model gateway request failed.", request_id)
    except (ValueError, AssertionError) as exc:
        log["error"] = type(exc).__name__
        return error(400, "Invalid or unsupported document.", request_id)
    except Exception as exc:
        # -- do not log exception messages, document content, or gateway credentials --
        log["error"] = type(exc).__name__
        return error(500, "Document processing failed.", request_id)
    finally:
        log["processing_ms"] = _ms(time.monotonic() - started)
    log.update(file_type=result["file_type"], pages=result["pages"], elements=result["elements"])
    return web.Response(
        text=result["body"],
        content_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "X-Request-Id": request_id,
            "X-Queue-Wait-Ms": str(queue_wait_ms),
            "X-Processing-Ms": str(log["processing_ms"]),
        },
    )


async def healthcheck(request: web.Request) -> web.Response:
    app = request.app
    settings = app[SETTINGS]
    scheduler = app[SCHEDULER]
    return web.json_response(
        {
            "status": "ok",
            "in_flight": scheduler.running,
            "queued": scheduler.queued,
            "pending": app[STATE]["pending"],
            "worker_restarts": app[POOL].restarts,
            "limits": {
                "max_concurrent_jobs": settings.max_concurrent_jobs,
                "max_jobs_per_key": settings.max_jobs_per_key,
                "max_pending_requests": settings.max_pending_requests,
                "queue_timeout_seconds": settings.queue_timeout,
                "job_timeout_seconds": settings.job_timeout,
                "max_upload_bytes": settings.max_upload,
            },
        },
        headers={"Cache-Control": "no-store"},
    )


def create_app(
    settings: Settings | None = None, executor_factory: Callable[[], Executor] | None = None
) -> web.Application:
    """Build the application. `executor_factory` replaces the process pool (used by tests)."""
    settings = settings or Settings.from_env()
    app = web.Application(client_max_size=settings.max_upload + MULTIPART_OVERHEAD)
    app[SETTINGS] = settings
    app[KEYS] = KeyCache(settings.gateway, settings.key_cache_seconds, settings.key_cache_size)
    app[SCHEDULER] = Scheduler(settings.max_concurrent_jobs, settings.max_jobs_per_key)
    app[STATE] = {"pending": 0}

    async def start_workers(app: web.Application) -> None:
        factory = executor_factory or functools.partial(process_pool, settings)
        app[POOL] = WorkerPool(factory, settings.max_concurrent_jobs, settings.prewarm)
        app[POOL].warm()

    async def stop_workers(app: web.Application) -> None:
        app[POOL].close()

    app.on_startup.append(start_workers)
    app.on_cleanup.append(stop_workers)
    app.router.add_post("/general/v0/general", partition_request)
    app.router.add_get("/healthcheck", healthcheck)
    return app


if __name__ == "__main__":
    os.environ.setdefault("DO_NOT_TRACK", "1")
    os.environ.setdefault("UNSTRUCTURED_DISABLE_NOTICE", "1")
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    web.run_app(
        create_app(),
        host=os.environ.get("UNITALK_API_HOST", "127.0.0.1"),
        port=8000,
        access_log=None,
    )
