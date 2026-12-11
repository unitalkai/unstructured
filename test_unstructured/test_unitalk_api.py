"""Local-only tests for the Unitalk API authentication boundary."""

import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from unstructured_client import UnstructuredClient
from unstructured_client.models import operations, shared

spec = importlib.util.spec_from_file_location(
    "unitalk_api", Path(__file__).parents[1] / "scripts" / "unitalk-api.py"
)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class TestUnitalkAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = TestClient(TestServer(api.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_missing_key_is_rejected_before_validation_or_processing(self):
        with patch.object(api, "validate_key", new_callable=AsyncMock) as validate:
            with patch.object(api, "process_document") as process:
                response = await self.client.post("/general/v0/general")
        self.assertEqual(response.status, 401)
        validate.assert_not_awaited()
        process.assert_not_called()

    async def test_rejected_key_never_reaches_processing(self):
        with patch.object(api, "validate_key", new=AsyncMock(return_value=401)):
            with patch.object(api, "process_document") as process:
                response = await self.client.post(
                    "/general/v0/general", headers={"unstructured-api-key": "bad"}
                )
        self.assertEqual(response.status, 401)
        process.assert_not_called()

    async def test_gateway_failure_is_fail_closed(self):
        with patch.object(api, "validate_key", new=AsyncMock(return_value=503)):
            with patch.object(api, "process_document") as process:
                response = await self.client.post(
                    "/general/v0/general", headers={"unstructured-api-key": "key"}
                )
        self.assertEqual(response.status, 503)
        process.assert_not_called()

    async def test_accepted_key_is_forwarded(self):
        form = FormData()
        form.add_field("files", b"hello", filename="test.txt")
        form.add_field("embed", "true")
        with patch.object(api, "validate_key", new=AsyncMock(return_value=200)) as validate:
            with patch.object(api, "process_document", return_value=[]) as process:
                response = await self.client.post(
                    "/general/v0/general",
                    headers={"unstructured-api-key": "client-key"},
                    data=form,
                )
        self.assertEqual(response.status, 200)
        validate.assert_awaited_once_with("client-key")
        process.assert_called_once_with(b"hello", "test.txt", "client-key", True)
        self.assertEqual(await response.json(), [])

    async def test_ambiguous_credentials_are_rejected(self):
        with patch.object(api, "validate_key", new_callable=AsyncMock) as validate:
            response = await self.client.post(
                "/general/v0/general",
                headers={"unstructured-api-key": "key", "Authorization": "Bearer other"},
            )
        self.assertEqual(response.status, 401)
        validate.assert_not_awaited()

    async def test_unstructured_sdk_default_partition_request(self):
        sdk = UnstructuredClient(
            api_key_auth="client-key", server_url=str(self.client.make_url("/")).rstrip("/")
        )
        request = operations.PartitionRequest(
            partition_parameters=shared.PartitionParameters(
                files=shared.Files(content=b"hello", file_name="test.txt")
            )
        )
        with patch.object(api, "validate_key", new=AsyncMock(return_value=200)):
            with patch.object(api, "process_document", return_value=[]) as process:
                response = await asyncio.to_thread(sdk.general.partition, request=request)
        self.assertEqual(response.status_code, 200)
        process.assert_called_once_with(b"hello", "test.txt", "client-key", False)

    async def test_text_partition_runs_with_validated_key(self):
        form = FormData()
        form.add_field("files", b"Hello world.", filename="test.txt")
        with patch.object(api, "validate_key", new=AsyncMock(return_value=200)):
            response = await self.client.post(
                "/general/v0/general",
                headers={"unstructured-api-key": "client-key"},
                data=form,
            )
        self.assertEqual(response.status, 200)
        elements = await response.json()
        self.assertEqual(elements[0]["text"], "Hello world.")


class TestModelSelection(unittest.TestCase):
    def test_pdf_and_image_forward_client_key_to_terra_vision_model(self):
        pdf_type = object()
        partition_vision = Mock(return_value=[])
        filetype = Mock()
        modules = {
            "unstructured.embed.litellm": SimpleNamespace(
                LiteLLMEmbeddingConfig=Mock(), LiteLLMEmbeddingEncoder=Mock()
            ),
            "unstructured.file_utils.filetype": SimpleNamespace(detect_filetype=filetype),
            "unstructured.file_utils.model": SimpleNamespace(
                FileType=SimpleNamespace(PDF=pdf_type)
            ),
            "unstructured.partition.auto": SimpleNamespace(partition=Mock()),
            "unstructured.partition.litellm": SimpleNamespace(
                partition_via_litellm=partition_vision
            ),
            "unstructured.staging.base": SimpleNamespace(elements_to_dicts=Mock(return_value=[])),
        }
        for detected in (pdf_type, SimpleNamespace(partitioner_shortname="image")):
            with self.subTest(file_type=detected), patch.dict(sys.modules, modules):
                filetype.return_value = detected
                self.assertEqual(api.process_document(b"data", "test", "client-key", False), [])
                self.assertEqual(
                    partition_vision.call_args.kwargs["model_name"], "azure_ai/gpt-5.6-terra"
                )
                self.assertEqual(partition_vision.call_args.kwargs["api_key"], "client-key")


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
        self.gateway = patch.object(api, "GATEWAY", str(self.server.make_url("/")).rstrip("/"))
        self.gateway.start()
        self.reply = "active"
        self.received_header = None

    async def asyncTearDown(self):
        self.gateway.stop()
        await self.server.close()

    async def test_key_is_accepted_by_authenticated_model_list(self):
        self.assertEqual(await api.validate_key("client-key"), 200)
        self.assertEqual(self.received_header, "Bearer client-key")

    async def test_gateway_rejected_keys_are_rejected(self):
        for reply in ("invalid", "forbidden"):
            with self.subTest(reply=reply):
                self.reply = reply
                self.assertEqual(await api.validate_key("client-key"), 401)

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
                self.assertEqual(await api.validate_key("client-key"), 503)


if __name__ == "__main__":
    unittest.main()
