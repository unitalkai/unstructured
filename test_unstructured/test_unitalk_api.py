"""Local-only tests for the Unitalk API: authentication, parameters, scheduling and workers."""

import asyncio
import dataclasses
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from unstructured_client import UnstructuredClient
from unstructured_client.models import operations, shared

spec = importlib.util.spec_from_file_location(
    "unitalk_api", Path(__file__).parents[1] / "scripts" / "unitalk-api.py"
)
api = importlib.util.module_from_spec(spec)
sys.modules["unitalk_api"] = api  # -- dataclasses resolve annotations through sys.modules --
spec.loader.exec_module(api)
worker = api.worker

EXAMPLE_DOCS = Path(__file__).parents[1] / "example-docs"
URL = "/general/v0/general"
KEY = {"unstructured-api-key": "client-key"}
DEFAULT_OPTIONS = {"strategy": "hi_res", "skip_infer_table_types": []}
BASE_URL = "https://llmgateway.unitalk.ai/v1"


def settings(**overrides):
    return dataclasses.replace(api.Settings(prewarm=False), **overrides)


def result(body="[]", elements=0):
    return {"body": body, "elements": elements, "pages": None, "file_type": "txt"}


def form(*fields, file=b"hello", filename="test.txt"):
    data = FormData(default_to_multipart=True)
    if file is not None:
        data.add_field("files", file, filename=filename)
    for name, value in fields:
        data.add_field(name, value)
    return data


class ServerTestCase(unittest.IsolatedAsyncioTestCase):
    """Runs the app with jobs in threads, so tests can patch the worker's functions."""

    settings = settings()

    async def asyncSetUp(self):
        await self.start(self.settings)

    async def start(self, app_settings):
        if getattr(self, "client", None) is not None:
            await self.client.close()
        self.app = api.create_app(
            app_settings,
            executor_factory=lambda: ThreadPoolExecutor(app_settings.max_concurrent_jobs),
        )
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.validate = AsyncMock(return_value=200)
        self.process = Mock(return_value=result())
        patchers = [
            patch.object(api, "validate_key", new=self.validate),
            patch.object(worker, "process_document", new=self.process),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.client.close()

    async def post(self, data=None, headers=KEY, **kwargs):
        return await self.client.post(URL, data=data, headers=headers, **kwargs)

    def options(self):
        self.process.assert_called_once()
        return self.process.call_args.args[3]


class TestAuthentication(ServerTestCase):
    async def test_missing_key_is_rejected_before_validation_or_processing(self):
        response = await self.post(headers={})
        assert response.status == 401
        self.validate.assert_not_awaited()
        self.process.assert_not_called()

    async def test_rejected_key_never_reaches_processing(self):
        self.validate.return_value = 401
        response = await self.post(form())
        assert response.status == 401
        self.process.assert_not_called()

    async def test_gateway_failure_is_fail_closed(self):
        self.validate.return_value = 503
        response = await self.post(form())
        assert response.status == 503
        self.process.assert_not_called()

    async def test_sdk_headers_with_empty_basic_authorization_are_accepted(self):
        headers = {"unstructured-api-key": "client-key", "Authorization": "Basic Og=="}
        response = await self.post(form(), headers=headers)
        assert response.status == 200
        self.validate.assert_awaited_once_with("client-key", "https://llmgateway.unitalk.ai")
        assert self.process.call_args.args[2] == "client-key"

    async def test_bearer_key_is_used_without_unstructured_api_key(self):
        for headers in (
            {"Authorization": "Bearer bearer-key"},
            {"Authorization": "bearer bearer-key", "unstructured-api-key": ""},
        ):
            with self.subTest(headers=headers):
                self.process.reset_mock()
                response = await self.post(form(), headers=headers)
                assert response.status == 200
                assert self.process.call_args.args[2] == "bearer-key"

    async def test_same_key_in_both_headers_is_accepted(self):
        headers = {"unstructured-api-key": "same", "Authorization": "Bearer same"}
        response = await self.post(form(), headers=headers)
        assert response.status == 200

    async def test_ambiguous_or_malformed_credentials_are_rejected(self):
        for headers in (
            {"unstructured-api-key": "key", "Authorization": "Bearer other"},
            {"Authorization": "Token key"},
            {"Authorization": "Basic Og=="},
            {"unstructured-api-key": "a b"},
            {"unstructured-api-key": "k" * (api.MAX_KEY_LENGTH + 1)},
            {"unstructured-api-key": " "},
        ):
            with self.subTest(headers=headers):
                response = await self.post(form(), headers=headers)
                assert response.status == 401
        multi = [("unstructured-api-key", "one"), ("unstructured-api-key", "two")]
        response = await self.client.post(URL, data=form(), headers=multi)
        assert response.status == 401
        self.validate.assert_not_awaited()


class TestKeyCache(ServerTestCase):
    settings = settings(key_cache_seconds=60, key_cache_size=2)

    async def test_validation_is_cached_per_key(self):
        for _ in range(3):
            assert (await self.post(form())).status == 200
        assert self.validate.await_count == 1
        await self.post(form(), headers={"unstructured-api-key": "other-key"})
        assert self.validate.await_count == 2

    async def test_failures_are_not_cached(self):
        self.validate.side_effect = [401, 503, 200, 200]
        statuses = [(await self.post(form())).status for _ in range(4)]
        assert statuses == [401, 503, 200, 200]
        assert self.validate.await_count == 3

    async def test_entries_expire_and_raw_keys_are_not_stored(self):
        await self.start(settings(key_cache_seconds=0.05))
        await self.post(form())
        cache = self.app[api.KEYS]
        assert list(cache._valid_until) == [hashlib.sha256(b"client-key").hexdigest()]
        assert "client-key" not in repr(vars(cache))
        await asyncio.sleep(0.1)
        await self.post(form())
        assert self.validate.await_count == 2

    async def test_cache_is_bounded(self):
        for name in ("one", "two", "three"):
            await self.post(form(), headers={"unstructured-api-key": name})
        assert len(self.app[api.KEYS]) == 2
        await self.post(form(), headers={"unstructured-api-key": "one"})  # -- evicted --
        assert self.validate.await_count == 4

    async def test_zero_seconds_disables_the_cache(self):
        await self.start(settings(key_cache_seconds=0))
        await self.post(form())
        await self.post(form())
        assert self.validate.await_count == 2

    async def test_concurrent_validations_of_one_key_share_a_gateway_request(self):
        release = asyncio.Event()

        async def slow_validation(key, gateway):
            await release.wait()
            return 200

        self.validate.side_effect = slow_validation
        requests = [asyncio.ensure_future(self.post(form())) for _ in range(3)]
        await asyncio.sleep(0.05)
        release.set()
        assert [r.status for r in await asyncio.gather(*requests)] == [200] * 3
        assert self.validate.await_count == 1


class TestParameters(ServerTestCase):
    async def test_defaults(self):
        response = await self.post(form())
        assert response.status == 200
        path, filename, key, options, base_url, embed, coordinates = self.process.call_args.args
        assert (filename, key, base_url) == ("test.txt", "client-key", BASE_URL)
        assert options == DEFAULT_OPTIONS
        assert (embed, coordinates) == (False, False)

    async def test_every_parameter_is_parsed_and_passed_through(self):
        fields = [
            ("strategy", "fast"),
            ("chunking_strategy", "by_title"),
            ("max_characters", "800"),
            ("new_after_n_chars", "600"),
            ("overlap", "20"),
            ("combine_under_n_chars", "100"),
            ("starting_page_number", "7"),
            ("overlap_all", "true"),
            ("multipage_sections", "false"),
            ("include_orig_elements", "true"),
            ("coordinates", "true"),
            ("unique_element_ids", "true"),
            ("pdf_infer_table_structure", "false"),
            ("include_page_breaks", "true"),
            ("include_slide_notes", "false"),
            ("xml_keep_tags", "true"),
            ("encoding", "utf-8"),
            ("languages", "eng"),
            ("languages", "deu"),
            ("output_format", "application/json"),
            ("embed", "true"),
            ("do_not_break_similarity_on_footer_header", "false"),
        ]
        response = await self.post(form(*fields))
        assert response.status == 200, await response.text()
        assert self.options() == {
            "strategy": "fast",
            "chunking_strategy": "by_title",
            "max_characters": 800,
            "new_after_n_chars": 600,
            "overlap": 20,
            "combine_text_under_n_chars": 100,
            "starting_page_number": 7,
            "overlap_all": True,
            "multipage_sections": False,
            "include_orig_elements": True,
            "unique_element_ids": True,
            "include_page_breaks": True,
            "include_slide_notes": False,
            "xml_keep_tags": True,
            "encoding": "utf-8",
            "languages": ["eng", "deu"],
        }
        embed, coordinates = self.process.call_args.args[5:]
        assert (embed, coordinates) == (True, True)

    async def test_strategies(self):
        for strategy in ("hi_res", "auto", "fast", "ocr_only"):
            with self.subTest(strategy=strategy):
                self.process.reset_mock()
                assert (await self.post(form(("strategy", strategy)))).status == 200
                assert self.options()["strategy"] == strategy

    async def test_chunking_strategies(self):
        for strategy in ("basic", "by_title", "by_page"):
            with self.subTest(strategy=strategy):
                self.process.reset_mock()
                data = form(("chunking_strategy", strategy), ("max_characters", "800"))
                assert (await self.post(data)).status == 200
                assert self.options()["chunking_strategy"] == strategy

    async def test_scira_style_by_page_request(self):
        data = form(
            ("strategy", "auto"),
            ("chunking_strategy", "by_page"),
            ("max_characters", "800"),
            ("unique_element_ids", "true"),
            ("split_pdf_page", "false"),
        )
        assert (await self.post(data)).status == 200
        assert self.options() == {
            **DEFAULT_OPTIONS,
            "strategy": "auto",
            "chunking_strategy": "by_page",
            "max_characters": 800,
            "unique_element_ids": True,
        }

    async def test_languages_repeat_use_list_syntax_or_commas(self):
        data = form(("languages[]", "eng"), ("languages[]", "fra"), ("languages", "deu, spa"))
        assert (await self.post(data)).status == 200
        assert self.options()["languages"] == ["eng", "fra", "deu", "spa"]

    async def test_sdk_split_pdf_fields_are_ignored(self):
        data = form(
            ("split_pdf_page", "true"),
            ("split_pdf_concurrency_level", "5"),
            ("split_pdf_allow_failed", "false"),
            ("split_pdf_cache_tmp_data", "false"),
            ("split_pdf_cache_tmp_data_dir", "/tmp"),
            ("split_pdf_page_range[]", "1"),
            ("split_pdf_page_range[]", "5"),
            ("split_pdf_page_range", "1,5"),
            ("split_pdf_something_new", "x"),
        )
        assert (await self.post(data)).status == 200
        assert self.options() == DEFAULT_OPTIONS

    async def test_null_values_of_nullable_fields_are_unset(self):
        data = form(("chunking_strategy", "null"), ("max_characters", ""), ("encoding", ""))
        assert (await self.post(data)).status == 200
        assert self.options() == DEFAULT_OPTIONS

    async def test_unknown_or_unsupported_fields_are_rejected_by_name(self):
        for name in ("colour", "extract_image_block_types", "hi_res_model_name", "strategy[]"):
            with self.subTest(name=name):
                response = await self.post(form((name, "x")))
                assert response.status == 400
                assert name in (await response.json())["error"]
        self.process.assert_not_called()

    async def test_bad_values_are_rejected_with_the_field_and_problem(self):
        cases = [
            (("strategy", "vlm"), "strategy must be one of"),
            (("chunking_strategy", "by_similarity"), "chunking_strategy must be one of"),
            (("max_characters", "abc"), "max_characters must be an integer"),
            (("max_characters", "0"), "max_characters must be between 1"),
            (("overlap", "-1"), "overlap must be between 0"),
            (("starting_page_number", "0"), "starting_page_number must be between 1"),
            (("combine_under_n_chars", "1.5"), "combine_under_n_chars must be an integer"),
            (("coordinates", "yes"), "coordinates must be true or false"),
            (("include_orig_elements", "1"), "include_orig_elements must be true or false"),
            (("embed", "maybe"), "embed must be true or false"),
            (("output_format", "text/csv"), "output_format must be application/json"),
            (("encoding", "no-such-codec"), "encoding is not a known"),
            (("languages", "e n"), "languages must contain"),
            (("split_pdf_page", "x" * 9000), "split_pdf_page is too long"),
        ]
        for field, message in cases:
            with self.subTest(field=field[0], value=field[1][:20]):
                response = await self.post(form(field))
                assert response.status == 400
                assert message in (await response.json())["error"]
        self.process.assert_not_called()

    async def test_invalid_chunking_combinations_are_rejected(self):
        data = form(("chunking_strategy", "basic"), ("max_characters", "100"), ("overlap", "200"))
        response = await self.post(data)
        assert response.status == 400
        assert "Invalid chunking options" in (await response.json())["error"]

    async def test_only_list_fields_may_repeat(self):
        response = await self.post(form(("strategy", "fast"), ("strategy", "fast")))
        assert response.status == 400
        assert "Duplicate multipart field: strategy" in (await response.json())["error"]
        data = form()
        data.add_field("files", b"other", filename="other.txt")
        assert (await self.post(data)).status == 400

    async def test_request_shape_errors(self):
        assert (await self.post(form(("strategy", "fast"), file=None))).status == 400
        assert (await self.post(form(filename="..", file=b"x"))).status == 400
        assert (await self.post(data="plain", headers=KEY)).status == 415

    async def test_unstructured_python_sdk_default_request(self):
        sdk = UnstructuredClient(
            api_key_auth="client-key", server_url=str(self.client.make_url("/")).rstrip("/")
        )
        request = operations.PartitionRequest(
            partition_parameters=shared.PartitionParameters(
                files=shared.Files(content=b"hello", file_name="test.txt")
            )
        )
        response = await asyncio.to_thread(sdk.general.partition, request=request)
        assert response.status_code == 200
        # -- the SDK sends its defaults explicitly; they are passed on unchanged --
        assert self.options() == {
            **DEFAULT_OPTIONS,
            "include_page_breaks": False,
            "include_slide_notes": True,
            "multipage_sections": True,
            "overlap": 0,
            "overlap_all": False,
            "unique_element_ids": False,
            "xml_keep_tags": False,
        }

    async def test_unstructured_python_sdk_request_with_chunking_and_languages(self):
        sdk = UnstructuredClient(
            api_key_auth="client-key", server_url=str(self.client.make_url("/")).rstrip("/")
        )
        request = operations.PartitionRequest(
            partition_parameters=shared.PartitionParameters(
                files=shared.Files(content=b"hello", file_name="test.txt"),
                strategy="fast",
                chunking_strategy="by_title",
                max_characters=800,
                combine_under_n_chars=50,
                include_orig_elements=True,
                coordinates=True,
                languages=["eng", "deu"],
                starting_page_number=3,
            )
        )
        response = await asyncio.to_thread(sdk.general.partition, request=request)
        assert response.status_code == 200
        options = self.options()
        assert options["languages"] == ["eng", "deu"]
        assert options["combine_text_under_n_chars"] == 50
        assert options["starting_page_number"] == 3
        assert self.process.call_args.args[6]


class TestResponsesAndLogging(ServerTestCase):
    async def test_success_returns_worker_body_with_headers(self):
        self.process.return_value = result(body='[{"text": "hi"}]', elements=1)
        response = await self.post(form())
        assert await response.json() == [{"text": "hi"}]
        assert response.headers["Cache-Control"] == "no-store"
        assert "X-Queue-Wait-Ms" in response.headers
        assert "X-Processing-Ms" in response.headers
        assert len(response.headers["X-Request-Id"]) == 16

    async def test_processing_errors_map_to_statuses(self):
        from unstructured.gateway.litellm import LiteLLMError

        for exc, status in (
            (ValueError("bad document"), 400),
            (LiteLLMError("gateway down"), 502),
            (worker.JobTimeout(), 504),
            (RuntimeError("secret text"), 500),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.process.side_effect = exc
                response = await self.post(form())
                assert response.status == status
                assert (str(exc) or "-") not in await response.text()

    async def test_one_json_log_line_per_request_without_key_or_file_name(self):
        self.process.return_value = {**result(elements=3), "pages": 2}
        with self.assertLogs("unitalk-api", level="INFO") as logs:
            await self.post(form(("strategy", "fast"), filename="secret-name.txt"))
            await self.post(headers={})
        assert len(logs.records) == 2
        line = json.loads(logs.records[0].getMessage())
        assert line["key"] == hashlib.sha256(b"client-key").hexdigest()[:8]
        assert {k: line[k] for k in ("status", "strategy", "elements", "pages", "file_type")} == {
            "status": 200,
            "strategy": "fast",
            "elements": 3,
            "pages": 2,
            "file_type": "txt",
        }
        for name in ("request_id", "upload_bytes", "queue_wait_ms", "processing_ms", "total_ms"):
            assert name in line
        for record in logs.records:
            assert "client-key" not in record.getMessage()
            assert "secret-name" not in record.getMessage()
        assert json.loads(logs.records[1].getMessage())["status"] == 401

    async def test_healthcheck_needs_no_key_and_reports_load(self):
        response = await self.client.get("/healthcheck")
        assert response.status == 200
        body = await response.json()
        assert body["status"] == "ok"
        assert (body["in_flight"], body["queued"]) == (0, 0)
        assert body["limits"]["max_concurrent_jobs"] == 2
        self.validate.assert_not_awaited()


class TestUploads(ServerTestCase):
    settings = settings(max_upload=1000)

    async def test_upload_over_the_limit_is_rejected_and_removed(self):
        created = []
        real_mkstemp = tempfile.mkstemp

        def tracking_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path

        with patch.object(api.tempfile, "mkstemp", side_effect=tracking_mkstemp):
            response = await self.post(form(file=b"x" * 1001))
        assert response.status == 413
        self.process.assert_not_called()
        assert len(created) == 1
        assert not os.path.exists(created[0])

    async def test_declared_length_over_the_limit_is_rejected_before_reading(self):
        response = await self.post(
            b"x",
            headers={
                **KEY,
                "Content-Type": "multipart/form-data; boundary=x",
                "Content-Length": str(1000 + api.MULTIPART_OVERHEAD + 1),
            },
        )
        assert response.status == 413

    async def test_upload_is_a_private_temporary_file_removed_after_success_or_failure(self):
        seen = {}

        def inspect(path, *args):
            seen["path"] = path
            seen["content"] = Path(path).read_bytes()
            seen["mode"] = os.stat(path).st_mode & 0o777
            if seen.get("fail"):
                raise RuntimeError("boom")
            return result()

        self.process.side_effect = inspect
        assert (await self.post(form(file=b"x" * 1000))).status == 200
        assert seen["content"] == b"x" * 1000
        assert seen["mode"] == 384
        assert not os.path.exists(seen["path"])
        seen["fail"] = True
        assert (await self.post(form())).status == 500
        assert not os.path.exists(seen["path"])


class TestConcurrency(ServerTestCase):
    settings = settings(max_concurrent_jobs=2, max_jobs_per_key=2, queue_timeout=0.3)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gate = threading.Event()
        self.started = threading.Semaphore(0)
        self.process.side_effect = self.blocking_factory()
        self.addCleanup(self.gate.set)

    async def wait_started(self, count):
        for _ in range(count):
            assert await asyncio.to_thread(self.started.acquire, True, 5)

    async def test_n_jobs_run_and_the_next_waits_then_gets_busy_with_retry_after(self):
        running = [asyncio.ensure_future(self.post(form())) for _ in range(2)]
        await self.wait_started(2)
        health = await (await self.client.get("/healthcheck")).json()
        assert health["in_flight"] == 2
        started = time.monotonic()
        response = await self.post(form())
        assert time.monotonic() - started >= 0.3
        assert response.status == 429
        assert response.headers["Retry-After"] == "10"
        self.gate.set()
        assert [r.status for r in await asyncio.gather(*running)] == [200, 200]

    async def test_a_waiting_request_runs_when_a_slot_frees(self):
        await self.start(dataclasses.replace(self.settings, queue_timeout=5))
        self.process.side_effect = self.blocking_factory()
        running = [asyncio.ensure_future(self.post(form())) for _ in range(3)]
        await self.wait_started(2)
        await asyncio.sleep(0.05)
        health = await (await self.client.get("/healthcheck")).json()
        assert (health["in_flight"], health["queued"]) == (2, 1)
        self.gate.set()
        responses = await asyncio.gather(*running)
        assert [r.status for r in responses] == [200, 200, 200]
        assert int(responses[2].headers["X-Queue-Wait-Ms"]) > 0

    def blocking_factory(self):
        def blocking(*args):
            self.started.release()
            self.gate.wait(5)
            return result()

        return blocking

    async def test_per_key_limit_leaves_slots_for_other_keys(self):
        await self.start(dataclasses.replace(self.settings, max_jobs_per_key=1))
        self.process.side_effect = self.blocking_factory()
        first = asyncio.ensure_future(self.post(form()))
        await self.wait_started(1)
        response = await self.post(form())  # -- same key: over its limit, waits, then busy --
        assert response.status == 429
        other = asyncio.ensure_future(self.post(form(), headers={"unstructured-api-key": "b"}))
        await self.wait_started(1)  # -- another key gets the free slot at once --
        self.gate.set()
        assert [r.status for r in await asyncio.gather(first, other)] == [200, 200]

    async def test_pending_requests_are_bounded(self):
        await self.start(dataclasses.replace(self.settings, max_pending_requests=2))
        self.process.side_effect = self.blocking_factory()
        running = [asyncio.ensure_future(self.post(form())) for _ in range(2)]
        await self.wait_started(2)
        started = time.monotonic()
        response = await self.post(form())
        assert time.monotonic() - started < 0.3
        assert response.status == 429
        assert "Retry-After" in response.headers
        self.gate.set()
        await asyncio.gather(*running)

    async def test_busy_status_can_be_503_for_sdk_retries(self):
        await self.start(dataclasses.replace(self.settings, max_concurrent_jobs=1, busy_status=503))
        self.process.side_effect = self.blocking_factory()
        first = asyncio.ensure_future(self.post(form()))
        await self.wait_started(1)
        response = await self.post(form())
        assert response.status == 503
        assert response.headers["Retry-After"] == "10"
        self.gate.set()
        await first


class TestScheduler(unittest.IsolatedAsyncioTestCase):
    async def test_freed_slot_goes_to_the_key_with_fewest_running_jobs(self):
        scheduler = api.Scheduler(slots=2, per_key=2)
        assert await scheduler.acquire("a", 1)
        assert await scheduler.acquire("a", 1)
        order = []

        async def wait(owner):
            await scheduler.acquire(owner, 5)
            order.append(owner)

        waiters = [asyncio.ensure_future(wait(owner)) for owner in ("a", "a", "b")]
        await asyncio.sleep(0)
        assert scheduler.queued == 3
        scheduler.release("a")
        await asyncio.sleep(0)
        assert order == ["b"]  # -- "b" has no running job, so it goes before "a" --
        scheduler.release("a")
        scheduler.release("b")
        await asyncio.gather(*waiters)
        assert order == ["b", "a", "a"]

    async def test_cancelled_waiter_does_not_leak_a_slot(self):
        scheduler = api.Scheduler(slots=1, per_key=1)
        assert await scheduler.acquire("a", 1)
        waiter = asyncio.ensure_future(scheduler.acquire("b", 5))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert scheduler.queued == 0
        scheduler.release("a")
        assert scheduler.running == 0
        assert await scheduler.acquire("b", 0)


class TestWorkerProcesses(unittest.IsolatedAsyncioTestCase):
    """Uses real worker processes (spawn), as the server does in production."""

    def pool(self):
        app_settings = settings(max_concurrent_jobs=1, start_method="spawn")
        pool = api.WorkerPool(lambda: api.process_pool(app_settings), 1, prewarm=False)
        self.addCleanup(pool.close)
        return pool

    async def test_crashed_worker_is_reported_and_the_pool_is_replaced(self):
        pool = self.pool()
        with pytest.raises(api.WorkerCrashed):
            await pool.run(os._exit, 1, timeout=60)
        assert pool.restarts == 1
        assert await pool.run(worker.ping, timeout=60)

    async def test_stuck_worker_is_killed_and_the_pool_is_replaced(self):
        pool = self.pool()
        assert await pool.run(worker.ping, timeout=60)  # -- worker started --
        with pytest.raises(api.WorkerTimeout):
            await pool.run(time.sleep, 30, timeout=0.5)
        assert pool.restarts == 1
        assert await pool.run(worker.ping, timeout=60)

    async def test_server_partitions_text_in_a_worker_process(self):
        app_settings = settings(max_concurrent_jobs=1, start_method="spawn")
        client = TestClient(TestServer(api.create_app(app_settings)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        data = form(("strategy", "fast"), file=b"Hello world.")
        with patch.object(api, "validate_key", new=AsyncMock(return_value=200)):
            response = await client.post(URL, headers=KEY, data=data)
        assert response.status == 200
        elements = await response.json()
        assert elements[0]["text"] == "Hello world."
        assert elements[0]["metadata"]["filename"] == "test.txt"


class TestWorker(unittest.TestCase):
    def write(self, content, suffix=".txt"):
        fd, path = tempfile.mkstemp(suffix=suffix)
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        self.addCleanup(os.unlink, path)
        return path

    def test_every_file_type_goes_through_partition_via_litellm(self):
        path = self.write(b"Hello world.")
        with patch(
            "unstructured.partition.litellm.partition_via_litellm", return_value=[]
        ) as partition:
            output = worker.process_document(
                path, "doc.docx", "client-key", {"strategy": "fast"}, BASE_URL, False, False
            )
        assert output["body"] == "[]"
        kwargs = partition.call_args.kwargs
        assert kwargs["metadata_filename"] == "doc.docx"
        assert kwargs["api_key"] == "client-key"
        assert kwargs["model_name"] == "azure_ai/gpt-5.6-terra"
        assert kwargs["base_url"] == BASE_URL
        assert kwargs["strategy"] == "fast"
        assert kwargs["file"].name == path

    def test_text_partition_with_chunking(self):
        path = self.write(b"Title\n\n" + b"Some words here. " * 40)
        output = worker.process_document(
            path,
            "notes.txt",
            "client-key",
            {
                "strategy": "fast",
                "chunking_strategy": "by_title",
                "max_characters": 200,
                "include_orig_elements": True,
            },
            BASE_URL,
            False,
            False,
        )
        elements = json.loads(output["body"])
        assert output["elements"] == len(elements)
        assert output["file_type"] == "txt"
        assert {e["type"] for e in elements} == {"CompositeElement"}
        assert all(len(e["text"]) <= 200 for e in elements)
        assert "orig_elements" in elements[0]["metadata"]

    def test_coordinates_are_dropped_unless_requested(self):
        from unstructured.documents.coordinates import PixelSpace
        from unstructured.documents.elements import Text

        def elements(**kwargs):
            points = ((0, 0), (0, 1), (1, 1), (1, 0))
            text = Text("hi", coordinates=points, coordinate_system=PixelSpace(10, 10))
            chunk = Text("chunk")
            chunk.metadata.orig_elements = [
                Text("orig", coordinates=points, coordinate_system=PixelSpace(10, 10))
            ]
            return [text, chunk]

        path = self.write(b"x")
        for coordinates in (False, True):
            with patch(
                "unstructured.partition.litellm.partition_via_litellm", side_effect=elements
            ):
                output = worker.process_document(
                    path, "a.txt", "k", {}, BASE_URL, False, coordinates
                )
            body = json.loads(output["body"])
            assert ("coordinates" in body[0]["metadata"]) == coordinates

    def test_starting_page_number_offsets_pages(self):
        pptx = EXAMPLE_DOCS / "fake-power-point.pptx"
        try:
            import pptx as _  # noqa: F401
        except ImportError:
            self.skipTest("python-pptx is not installed")
        output = worker.process_document(
            str(pptx),
            "deck.pptx",
            "k",
            {"strategy": "fast", "starting_page_number": 5},
            BASE_URL,
            False,
            False,
        )
        pages = {e["metadata"].get("page_number") for e in json.loads(output["body"])}
        assert min(pages - {None}) == 5

    def test_time_limit_raises_job_timeout(self):
        with patch.object(worker, "process_document", side_effect=lambda *a: time.sleep(2)):
            started = time.monotonic()
            with pytest.raises(worker.JobTimeout):
                worker.run_job(
                    "p",
                    "f",
                    "k",
                    {},
                    base_url=BASE_URL,
                    embed=False,
                    coordinates=False,
                    time_limit=0.1,
                )
        assert time.monotonic() - started < 1.5


class TestSettings(unittest.TestCase):
    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=True):
            loaded = api.Settings.from_env()
        assert loaded == api.Settings()
        assert loaded.max_upload == 200 * 1024 * 1024
        assert loaded.gateway == "https://llmgateway.unitalk.ai"

    def test_environment_overrides(self):
        env = {
            "UNITALK_GATEWAY_URL": "http://127.0.0.1:4000/",
            "MAX_CONCURRENT_JOBS": "3",
            "MAX_JOBS_PER_KEY": "2",
            "QUEUE_TIMEOUT_SECONDS": "5",
            "MAX_UPLOAD_MB": "1",
            "KEY_CACHE_SECONDS": "0",
            "WORKER_MAX_TASKS": "10",
            "JOB_TIMEOUT_SECONDS": "60",
            "BUSY_STATUS_CODE": "503",
            "WORKER_PREWARM": "false",
            "WORKER_PRELOAD": "false",
            "WORKER_START_METHOD": "spawn",
        }
        with patch.dict(os.environ, env, clear=True):
            loaded = api.Settings.from_env()
        assert loaded.gateway == "http://127.0.0.1:4000"
        assert (loaded.max_concurrent_jobs, loaded.max_jobs_per_key) == (3, 2)
        assert (loaded.queue_timeout, loaded.max_upload) == (5.0, 1024 * 1024)
        assert (loaded.key_cache_seconds, loaded.worker_max_tasks) == (0.0, 10)
        assert (loaded.job_timeout, loaded.busy_status) == (60.0, 503)
        assert (loaded.prewarm, loaded.preload, loaded.start_method) == (False, False, "spawn")

    def test_invalid_values_stop_start_up(self):
        for env in (
            {"MAX_CONCURRENT_JOBS": "0"},
            {"MAX_CONCURRENT_JOBS": "two"},
            {"BUSY_STATUS_CODE": "500"},
            {"WORKER_START_METHOD": "fork"},
            {"WORKER_PREWARM": "perhaps"},
            {"UNITALK_GATEWAY_URL": "ftp://gateway"},
            {"UNITALK_GATEWAY_URL": "https://user:pw@gateway"},
        ):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                with pytest.raises(SystemExit):
                    api.Settings.from_env()


class TestGatewayValidation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def model_list(request):
            self.received_header = request.headers.get("Authorization")
            if self.reply == "invalid":
                return web.Response(status=401)
            if self.reply == "forbidden":
                return web.Response(status=403)
            if self.reply == "not_found":
                return web.Response(status=404)
            if self.reply == "unavailable":
                return web.Response(status=503)
            if self.reply == "redirect":
                raise web.HTTPFound("/other")
            if self.reply == "malformed":
                return web.Response(text="not json")
            if self.reply == "unexpected_json":
                return web.json_response({"error": "not a model list"})
            if self.reply == "invalid_list":
                return web.json_response({"object": "list", "data": "not a list"})
            if self.reply == "oversize":
                return web.Response(body=b"x" * 65537)
            return web.json_response({"object": "list", "data": []})

        app = web.Application()
        app.router.add_get("/v1/models", model_list)
        self.server = TestServer(app)
        await self.server.start_server()
        self.gateway = str(self.server.make_url("/")).rstrip("/")
        self.reply = "active"
        self.received_header = None

    async def asyncTearDown(self):
        await self.server.close()

    async def test_key_is_accepted_by_authenticated_model_list(self):
        assert await api.validate_key("client-key", self.gateway) == 200
        assert self.received_header == "Bearer client-key"

    async def test_gateway_rejected_keys_are_rejected(self):
        for reply in ("invalid", "forbidden"):
            with self.subTest(reply=reply):
                self.reply = reply
                assert await api.validate_key("client-key", self.gateway) == 401

    async def test_unexpected_gateway_responses_fail_closed(self):
        for reply in (
            "not_found",
            "unavailable",
            "redirect",
            "malformed",
            "unexpected_json",
            "invalid_list",
            "oversize",
        ):
            with self.subTest(reply=reply):
                self.reply = reply
                assert await api.validate_key("client-key", self.gateway) == 503

    async def test_server_validates_against_the_configured_gateway(self):
        app = api.create_app(
            settings(gateway=self.gateway), executor_factory=lambda: ThreadPoolExecutor(1)
        )
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        with patch.object(worker, "process_document", return_value=result()):
            response = await client.post(URL, headers=KEY, data=form())
            assert response.status == 200
            self.reply = "invalid"
            response = await client.post(
                URL, headers={"unstructured-api-key": "other"}, data=form()
            )
            assert response.status == 401


if __name__ == "__main__":
    unittest.main()
