"""Small, gateway-authenticated HTTP interface for the Unitalk container.

This is not a complete implementation of the Unstructured hosted API.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
from pathlib import PurePath
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, web

GATEWAY = "https://llmgateway.unitalk.ai"
VISION_MODEL = "azure_ai/gpt-5.6-terra"
EMBEDDING_MODEL = "azure_ai/text-embedding-3-small"
MAX_UPLOAD = 20 * 1024 * 1024
MAX_KEY_LENGTH = 2048
LOG = logging.getLogger("unitalk-api")
PROCESSING_LOCK = web.AppKey("processing_lock", asyncio.Lock)
SDK_DEFAULT_FIELDS = {
    "coordinates": b"false",
    "do_not_break_similarity_on_footer_header": b"false",
    "include_page_breaks": b"false",
    "include_slide_notes": b"true",
    "multipage_sections": b"true",
    "output_format": b"application/json",
    "overlap": b"0",
    "overlap_all": b"false",
    "pdf_infer_table_structure": b"true",
    "split_pdf_allow_failed": b"false",
    "split_pdf_cache_tmp_data": b"false",
    "split_pdf_concurrency_level": b"5",
    "split_pdf_page": b"true",
    "strategy": b"hi_res",
    "unique_element_ids": b"false",
    "xml_keep_tags": b"false",
}


def error(status: int, message: str) -> web.Response:
    return web.json_response(
        {"error": message}, status=status, headers={"Cache-Control": "no-store"}
    )


def client_key(request: web.Request) -> str | None:
    keys = request.headers.getall("unstructured-api-key", [])
    authorization = request.headers.getall("Authorization", [])
    if len(keys) + len(authorization) != 1:
        return None
    if authorization:
        scheme, separator, key = authorization[0].partition(" ")
        if not separator or scheme.lower() != "bearer":
            return None
    else:
        key = keys[0]
    key = key.strip()
    if not key or len(key) > MAX_KEY_LENGTH or any(c.isspace() for c in key):
        return None
    return key


async def validate_key(key: str) -> int:
    """Accept a key only when the fixed gateway returns an authenticated model list."""
    try:
        timeout = ClientTimeout(total=10)
        async with ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.get(
                f"{GATEWAY}/v1/models",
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


def process_document(data: bytes, filename: str, key: str, embed: bool) -> list[dict[str, Any]]:
    from unstructured.embed.litellm import LiteLLMEmbeddingConfig, LiteLLMEmbeddingEncoder
    from unstructured.file_utils.filetype import detect_filetype
    from unstructured.file_utils.model import FileType
    from unstructured.partition.auto import partition
    from unstructured.partition.litellm import partition_via_litellm
    from unstructured.staging.base import elements_to_dicts

    source = io.BytesIO(data)
    file_type = detect_filetype(file=source, metadata_file_path=filename)
    source.seek(0)
    if file_type == FileType.PDF or file_type.partitioner_shortname == "image":
        elements = partition_via_litellm(
            file=source,
            metadata_filename=filename,
            api_key=key,
            model_name=VISION_MODEL,
            skip_infer_table_types=[],
        )
    else:
        elements = partition(file=source, metadata_filename=filename)
    if embed and elements:
        encoder = LiteLLMEmbeddingEncoder(
            config=LiteLLMEmbeddingConfig(api_key=key, model_name=EMBEDDING_MODEL)
        )
        encoder.embed_documents(elements)
    return elements_to_dicts(elements)


async def partition_request(request: web.Request) -> web.Response:
    key = client_key(request)
    if key is None:
        return error(401, "A single API key is required.")
    status = await validate_key(key)
    if status != 200:
        return error(status, "Invalid API key." if status == 401 else "Key validation unavailable.")
    if request.content_type != "multipart/form-data":
        return error(415, "Expected multipart/form-data.")
    if request.content_length is not None and request.content_length > MAX_UPLOAD + 65536:
        return error(413, "Upload is too large.")

    # A single worker prevents expensive concurrent processing from exhausting this host.
    lock = request.app[PROCESSING_LOCK]
    if lock.locked():
        return error(429, "The service is busy.")
    async with lock:
        try:
            reader = await request.multipart()
            file_data = None
            filename = None
            embed = False
            seen_fields: set[str] = set()
            while part := await reader.next():
                if not part.name or part.name in seen_fields:
                    return error(400, "Duplicate or unnamed field.")
                seen_fields.add(part.name)
                if part.name == "files":
                    if not part.filename:
                        return error(400, "A file name is required.")
                    filename = PurePath(part.filename.replace("\\", "/")).name[:255]
                    if not filename or filename in (".", ".."):
                        return error(400, "Invalid file name.")
                    content = bytearray()
                    while chunk := await part.read_chunk():
                        content.extend(chunk)
                        if len(content) > MAX_UPLOAD:
                            return error(413, "Upload is too large.")
                    file_data = bytes(content)
                elif part.name == "embed":
                    value = await part.read_chunk(size=8192)
                    if not part.at_eof() or value not in (b"true", b"false"):
                        return error(400, "embed must be true or false.")
                    embed = value == b"true"
                elif part.name in SDK_DEFAULT_FIELDS:
                    value = await part.read_chunk(size=8192)
                    if not part.at_eof() or value != SDK_DEFAULT_FIELDS[part.name]:
                        return error(400, "Unsupported multipart field value.")
                else:
                    return error(400, "Unsupported multipart field.")
            if file_data is None or filename is None:
                return error(400, "The files field is required.")
            result = await asyncio.to_thread(process_document, file_data, filename, key, embed)
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except (ValueError, AssertionError):
            return error(400, "Invalid or unsupported document.")
        except Exception:
            # Do not log exceptions, document content, or gateway credentials.
            LOG.error("Document processing failed")
            return error(500, "Document processing failed.")


def create_app() -> web.Application:
    app = web.Application(client_max_size=MAX_UPLOAD + 65536)
    app[PROCESSING_LOCK] = asyncio.Lock()
    app.router.add_post("/general/v0/general", partition_request)
    return app


if __name__ == "__main__":
    os.environ.setdefault("DO_NOT_TRACK", "1")
    web.run_app(
        create_app(),
        host=os.environ.get("UNITALK_API_HOST", "127.0.0.1"),
        port=8000,
        access_log=None,
    )
