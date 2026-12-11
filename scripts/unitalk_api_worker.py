"""Document processing for `unitalk-api.py`, run in worker processes.

Kept apart from the HTTP server so a process pool can import it by name. Nothing here logs keys or
document content.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import threading
from typing import Any

VISION_MODEL = "azure_ai/gpt-5.6-terra"
EMBEDDING_MODEL = "azure_ai/text-embedding-3-small"


class JobTimeout(BaseException):
    """Raised inside a worker when a job runs past its time limit.

    A `BaseException`, so library code that catches `Exception` cannot swallow it.
    """


# -- the partitioning stack; the per-format partitioners are otherwise loaded lazily by
# -- `partition()`. Modules whose extras are not installed are skipped.
PRELOAD_MODULES = (
    "unstructured.partition.auto",
    "unstructured.partition.litellm",
    "unstructured.staging.base",
    "unstructured.embed.litellm",
    *(
        f"unstructured.partition.{name}"
        for name in ("pdf", "docx", "pptx", "xlsx", "html", "email", "md", "text", "csv")
    ),
)


def warm_up(prewarm: bool) -> None:
    """Pool initializer: import the partitioning stack once per worker, before its first job.

    Instant when the forkserver already imported it (see `unitalk-api.py`).
    """
    if not prewarm:
        return
    import importlib

    for name in PRELOAD_MODULES:
        with contextlib.suppress(ImportError):
            importlib.import_module(name)
    # -- first calls load the spaCy sentence model and the langdetect profiles (about 1 s) --
    with contextlib.suppress(Exception):
        from unstructured.nlp.tokenize import sent_tokenize

        sent_tokenize("Warm up the sentence tokenizer.")
    with contextlib.suppress(Exception):
        from unstructured.partition.common.lang import detect_languages

        detect_languages("Warm up the language detector with an English sentence.")


# -- set by `unitalk-api.py` for its forkserver only: the forkserver imports this module and warms
# -- up once, so every worker forked from it, recycled ones included, starts warm. No model of the
# -- hi_res stack is loaded and no thread is started here.
if os.environ.get("UNITALK_FORKSERVER_PRELOAD") == "1":
    warm_up(True)


def ping() -> bool:
    """No-op job used to start the workers at server startup."""
    return True


def _on_timeout(signum: int, frame: Any) -> None:
    raise JobTimeout


def run_job(
    path: str,
    filename: str,
    key: str,
    options: dict[str, Any],
    *,
    base_url: str,
    embed: bool,
    coordinates: bool,
    time_limit: float,
) -> dict[str, Any]:
    """Partition the uploaded file at `path` within `time_limit` seconds.

    Returns a JSON-serialisable dict with the response body already encoded, so the server's
    event loop does not serialise large element lists. Raises `JobTimeout` when the time limit is
    reached. The limit is a Python-level alarm, set only in a worker process's main thread: native
    code that does not return to the interpreter is stopped by the server killing the worker.
    """
    if threading.current_thread() is not threading.main_thread():
        return process_document(path, filename, key, options, base_url, embed, coordinates)
    previous = signal.signal(signal.SIGALRM, _on_timeout)
    signal.setitimer(signal.ITIMER_REAL, max(time_limit, 0.001))
    try:
        return process_document(path, filename, key, options, base_url, embed, coordinates)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def process_document(
    path: str,
    filename: str,
    key: str,
    options: dict[str, Any],
    base_url: str,
    embed: bool,
    coordinates: bool,
) -> dict[str, Any]:
    from unstructured.embed.litellm import LiteLLMEmbeddingConfig, LiteLLMEmbeddingEncoder
    from unstructured.file_utils.filetype import detect_filetype
    from unstructured.partition.litellm import partition_via_litellm
    from unstructured.staging.base import elements_to_dicts

    with open(path, "rb") as source:
        file_type = detect_filetype(file=source, metadata_file_path=filename)
        source.seek(0)
        # -- every file type goes through partition_via_litellm(): only PDFs and images with the
        # -- hi_res/auto strategy are enriched by the vision model; the rest is partitioned locally.
        elements = partition_via_litellm(
            file=source,
            metadata_filename=filename,
            api_key=key,
            model_name=VISION_MODEL,
            base_url=base_url,
            **options,
        )
    if not coordinates:
        _drop_coordinates(elements)
    if embed and elements:
        encoder = LiteLLMEmbeddingEncoder(
            config=LiteLLMEmbeddingConfig(
                api_key=key, model_name=EMBEDDING_MODEL, base_url=base_url
            )
        )
        encoder.embed_documents(elements)
    pages = {e.metadata.page_number for e in elements if e.metadata.page_number is not None}
    return {
        "body": json.dumps(elements_to_dicts(elements)),
        "elements": len(elements),
        "pages": len(pages) or None,
        "file_type": file_type.name.lower(),
    }


def _drop_coordinates(elements: list[Any]) -> None:
    """Match the hosted API's `coordinates=false`: no coordinates in output, chunks included."""
    for element in elements:
        element.metadata.coordinates = None
        for original in element.metadata.orig_elements or ():
            original.metadata.coordinates = None
