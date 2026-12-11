import io
import json
from unittest.mock import Mock

import pytest

from unstructured.documents.elements import ElementMetadata, Image, Table, Text, Title
from unstructured.file_utils.model import FileType
from unstructured.gateway.litellm import LiteLLMClient, LiteLLMError
from unstructured.partition.litellm import partition_via_litellm


@pytest.fixture(autouse=True)
def hi_res_available(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "dependency_exists", lambda name: True)


def vision_response(data, finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason, "message": {"content": json.dumps(data)}}]}


def test_partition_enriches_selected_regions_and_preserves_metadata(monkeypatch):
    import unstructured.partition.litellm as module

    original = [
        Text("local text"),
        Image(
            "old image text",
            metadata=ElementMetadata(
                page_number=1, image_base64="aW1hZ2U=", image_mime_type="image/jpeg"
            ),
        ),
        Table(
            "old table text",
            metadata=ElementMetadata(
                page_number=2, image_base64="dGFibGU=", image_mime_type="image/jpeg"
            ),
        ),
    ]
    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    local_partition = Mock(return_value=original)
    monkeypatch.setattr(module, "partition", local_partition)
    calls = []

    def post(client, endpoint, payload):
        calls.append((client._config, endpoint, payload))
        if len(calls) == 1:
            return vision_response({"text": "image text"})
        return vision_response(
            {"table_html": '<table><tr><td onclick="bad()">A</td><td>B</td></tr></table>'}
        )

    monkeypatch.setattr(LiteLLMClient, "post", post)
    result = partition_via_litellm(
        filename="document.pdf",
        api_key="caller-key",
        model_name="company-vision",
        base_url="https://gateway.test/v1",
    )

    assert [e.text for e in result] == ["local text", "image text", "A B"]
    assert result[2].metadata.page_number == 2
    assert result[2].metadata.table_extraction_method == "vlm"
    assert "onclick" not in result[2].metadata.text_as_html
    assert result[1].metadata.image_base64 is None
    assert result[2].metadata.image_base64 is None
    assert original[1].text == "old image text"
    assert original[2].text == "old table text"
    assert all(call[0].api_key == "caller-key" for call in calls)
    assert all(call[1] == "chat/completions" for call in calls)
    assert calls[0][2]["model"] == "company-vision"
    assert calls[0][2]["messages"][0]["content"][1]["image_url"]["url"] == (
        "data:image/jpeg;base64,aW1hZ2U="
    )
    assert local_partition.call_args.kwargs["strategy"] == "hi_res"
    assert local_partition.call_args.kwargs["extract_image_block_types"] == ["Image", "Table"]
    assert "api_key" not in local_partition.call_args.kwargs


def test_retains_crops_only_when_requested(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PNG))
    monkeypatch.setattr(
        module,
        "partition",
        Mock(
            return_value=[
                Image("", metadata=ElementMetadata(image_base64="abc", image_mime_type="image/png"))
            ]
        ),
    )
    monkeypatch.setattr(LiteLLMClient, "post", Mock(return_value=vision_response({"text": ""})))
    result = partition_via_litellm(
        filename="image.png", api_key="key", model_name="vision", include_image_payload=True
    )
    assert result[0].metadata.image_base64 == "abc"


@pytest.mark.parametrize(
    ("content", "category", "expected"),
    [
        ('```json\n{"text": "transcribed"}\n```', "Image", {"text": "transcribed"}),
        (
            '```\n{"table_html": "<table><tr><td>x</td></tr></table>"}\n```',
            "Table",
            {"table_html": "<table><tr><td>x</td></tr></table>"},
        ),
        (' \n```JSON\r\n{"text": ""}\r\n```\n', "Image", {"text": ""}),
    ],
)
def test_extract_accepts_fenced_json(content, category, expected):
    from unstructured.partition.litellm import _extract

    client = Mock()
    client.post.return_value = {
        "choices": [{"finish_reason": "stop", "message": {"content": content}}]
    }
    assert _extract(client, "vision", category, "abc", "image/png") == expected


@pytest.mark.parametrize(
    "content",
    [
        'text before\n```json\n{"text": "x"}\n```',
        '```json\n{"text": "x"}\n```\ntext after',
        '```javascript\n{"text": "x"}\n```',
        '```json\n{"text": "x"}',
    ],
)
def test_extract_rejects_ambiguous_or_incomplete_fenced_json(content):
    from unstructured.partition.litellm import _extract

    client = Mock()
    client.post.return_value = {
        "choices": [{"finish_reason": "stop", "message": {"content": content}}]
    }
    with pytest.raises(LiteLLMError):
        _extract(client, "vision", "Image", "abc", "image/png")


def test_missing_crop_is_an_error(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "partition", Mock(return_value=[Table("table")]))
    with pytest.raises(LiteLLMError, match="no image crop"):
        partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")


def test_no_detected_regions_needs_no_gateway_request(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "partition", Mock(return_value=[Text("local text")]))
    post = Mock()
    monkeypatch.setattr(LiteLLMClient, "post", post)
    elements = partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")
    assert elements[0].text == "local text"
    post.assert_not_called()


def test_missing_hi_res_does_not_silently_fallback(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "dependency_exists", lambda name: False)
    with pytest.raises(ImportError, match="hi_res"):
        partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")


@pytest.mark.parametrize(
    "response",
    [
        {"choices": []},
        {"choices": [None]},
        vision_response({"table_html": "<p>not a table</p>"}),
        vision_response({"table_html": "<table><tr><td>x</td></tr></table>"}, "length"),
    ],
)
def test_invalid_vision_response_fails_without_mutating_local_elements(monkeypatch, response):
    import unstructured.partition.litellm as module

    table = Table(
        "original", metadata=ElementMetadata(image_base64="abc", image_mime_type="image/png")
    )
    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    monkeypatch.setattr(module, "partition", Mock(return_value=[table]))
    monkeypatch.setattr(LiteLLMClient, "post", Mock(return_value=response))
    with pytest.raises(LiteLLMError):
        partition_via_litellm(filename="document.pdf", api_key="key", model_name="vision")
    assert table.text == "original"
    assert table.metadata.text_as_html is None


@pytest.mark.parametrize(
    "kwarg",
    [
        "extract_images_in_pdf",
        "extract_image_block_types",
        "extract_image_block_output_dir",
        "extract_image_block_to_payload",
        "url",
    ],
)
def test_rejects_controlled_kwargs_before_partitioning(monkeypatch, kwarg):
    import unstructured.partition.litellm as module

    local_partition = Mock()
    monkeypatch.setattr(module, "partition", local_partition)
    with pytest.raises(ValueError, match=f"controls image extraction.*{kwarg}"):
        partition_via_litellm(
            filename="file.pdf", api_key="key", model_name="vision", **{kwarg: True}
        )
    local_partition.assert_not_called()


@pytest.mark.parametrize("strategy", ["vlm", "HI_RES", "", None])
def test_rejects_unknown_strategy(monkeypatch, strategy):
    import unstructured.partition.litellm as module

    local_partition = Mock()
    monkeypatch.setattr(module, "partition", local_partition)
    with pytest.raises(ValueError, match="Unsupported strategy"):
        partition_via_litellm(
            filename="file.pdf", api_key="key", model_name="vision", strategy=strategy
        )
    local_partition.assert_not_called()


def enrichable_elements():
    return [
        Title("Quarterly report"),
        Text("Revenue grew in every region."),
        Image(
            "",
            metadata=ElementMetadata(
                page_number=1, image_base64="aW1hZ2U=", image_mime_type="image/png"
            ),
        ),
        Table(
            "garbled ocr",
            metadata=ElementMetadata(
                page_number=1, image_base64="dGFibGU=", image_mime_type="image/png"
            ),
        ),
    ]


def fake_vision_post(endpoint, payload):
    prompt = payload["messages"][0]["content"][0]["text"]
    if "table" in prompt.lower():
        return vision_response(
            {
                "table_html": "<table><tr><th>Region</th><th>Q1</th></tr>"
                "<tr><td>EMEA</td><td>42</td></tr></table>"
            }
        )
    return vision_response({"text": "Chart: revenue by region"})


@pytest.fixture
def no_network(monkeypatch):
    """Fail the test if anything reaches the HTTP layer of the gateway client."""
    import unstructured.gateway.litellm as gateway

    post = Mock(side_effect=AssertionError("unexpected gateway request"))
    monkeypatch.setattr(gateway.requests, "post", post)
    return post


@pytest.mark.parametrize("strategy", [None, "hi_res", "auto"])
@pytest.mark.parametrize("file_type", [FileType.PDF, FileType.PNG])
def test_hi_res_and_auto_enrich_pdf_and_images_with_hi_res(monkeypatch, strategy, file_type):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=file_type))
    local_partition = Mock(return_value=enrichable_elements())
    monkeypatch.setattr(module, "partition", local_partition)
    post = Mock(side_effect=fake_vision_post)
    monkeypatch.setattr(LiteLLMClient, "post", post)
    kwargs = {} if strategy is None else {"strategy": strategy}

    elements = partition_via_litellm(
        filename="document", api_key="key", model_name="vision", **kwargs
    )

    assert post.call_count == 2
    assert [e.text for e in elements][2:] == ["Chart: revenue by region", "Region Q1 EMEA 42"]
    assert local_partition.call_args.kwargs["strategy"] == "hi_res"
    assert local_partition.call_args.kwargs["extract_image_block_to_payload"] is True


@pytest.mark.parametrize("strategy", ["fast", "ocr_only"])
def test_fast_and_ocr_only_skip_the_gateway(monkeypatch, no_network, strategy):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    # -- hi_res dependencies are not needed when not enriching --
    monkeypatch.setattr(module, "dependency_exists", lambda name: False)
    local_elements = enrichable_elements()
    local_partition = Mock(return_value=local_elements)
    monkeypatch.setattr(module, "partition", local_partition)
    client_cls = Mock()
    monkeypatch.setattr(module, "LiteLLMClient", client_cls)

    elements = partition_via_litellm(
        filename="document.pdf",
        api_key="key",
        model_name="vision",
        strategy=strategy,
        languages=["eng"],
    )

    client_cls.assert_not_called()
    no_network.assert_not_called()
    assert elements == local_elements
    assert local_partition.call_args.kwargs == {
        "filename": "document.pdf",
        "file": None,
        "strategy": strategy,
        "languages": ["eng"],
    }


@pytest.mark.parametrize("file_type", [FileType.TXT, FileType.DOCX, FileType.HTML, FileType.EML])
@pytest.mark.parametrize("strategy", ["hi_res", "auto", "fast"])
def test_non_pdf_or_image_falls_back_to_plain_partition(
    monkeypatch, no_network, file_type, strategy
):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=file_type))
    monkeypatch.setattr(module, "dependency_exists", lambda name: False)
    local_partition = Mock(return_value=[Title("Heading"), Text("Body")])
    monkeypatch.setattr(module, "partition", local_partition)
    client_cls = Mock()
    monkeypatch.setattr(module, "LiteLLMClient", client_cls)

    elements = partition_via_litellm(
        filename="file", api_key="key", model_name="vision", strategy=strategy
    )

    client_cls.assert_not_called()
    assert [e.text for e in elements] == ["Heading", "Body"]
    assert local_partition.call_args.kwargs == {
        "filename": "file",
        "file": None,
        "strategy": strategy,
    }


def test_file_object_falls_back_and_is_rewound(monkeypatch, no_network):
    import unstructured.partition.litellm as module

    file = io.BytesIO(b"hello world")
    file.read()
    seen = []

    def local_partition(filename, file, **kwargs):
        seen.append(file.tell())
        return [Text(file.read().decode())]

    monkeypatch.setattr(module, "partition", local_partition)
    monkeypatch.setattr(module, "LiteLLMClient", Mock(side_effect=AssertionError))
    elements = partition_via_litellm(
        file=file, api_key="key", model_name="vision", content_type="text/plain"
    )
    assert seen == [0]
    assert elements[0].text == "hello world"


def test_key_is_still_validated_when_not_enriching(monkeypatch):
    import unstructured.partition.litellm as module

    local_partition = Mock()
    monkeypatch.setattr(module, "partition", local_partition)
    with pytest.raises(ValueError, match="API key"):
        partition_via_litellm(
            filename="document.pdf", api_key=" ", model_name="vision", strategy="fast"
        )
    local_partition.assert_not_called()


@pytest.mark.parametrize("include_orig_elements", [True, False])
def test_chunking_runs_once_after_enrichment_and_keeps_enriched_content(
    monkeypatch, include_orig_elements
):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    local_partition = Mock(return_value=enrichable_elements())
    monkeypatch.setattr(module, "partition", local_partition)
    monkeypatch.setattr(LiteLLMClient, "post", Mock(side_effect=fake_vision_post))
    chunk_spy = Mock(wraps=module.chunk)
    monkeypatch.setattr(module, "chunk", chunk_spy)

    chunks = partition_via_litellm(
        filename="document.pdf",
        api_key="key",
        model_name="vision",
        strategy="auto",
        chunking_strategy="by_title",
        max_characters=800,
        new_after_n_chars=700,
        combine_text_under_n_chars=0,
        multipage_sections=True,
        overlap=0,
        overlap_all=False,
        include_orig_elements=include_orig_elements,
        languages=["eng"],
    )

    # -- chunking kwargs never reach the inner partition() call --
    partition_kwargs = local_partition.call_args.kwargs
    assert "chunking_strategy" not in partition_kwargs
    assert (
        not {
            "max_characters",
            "new_after_n_chars",
            "combine_text_under_n_chars",
            "multipage_sections",
            "overlap",
            "overlap_all",
            "include_orig_elements",
        }
        & partition_kwargs.keys()
    )
    assert partition_kwargs["languages"] == ["eng"]

    # -- one dry-run validation on no elements, then exactly one real chunking pass --
    assert [c.args[0] for c in chunk_spy.call_args_list][0] == []
    assert chunk_spy.call_count == 2
    assert chunk_spy.call_args.kwargs["max_characters"] == 800

    assert [type(c).__name__ for c in chunks] == ["CompositeElement", "Table"]
    assert "Chart: revenue by region" in chunks[0].text
    assert "Revenue grew in every region." in chunks[0].text
    table = chunks[1]
    assert table.text == "Region Q1 EMEA 42"
    assert "<td>EMEA</td>" in table.metadata.text_as_html
    assert table.metadata.table_extraction_method == "vlm"

    if include_orig_elements:
        orig = chunks[0].metadata.orig_elements
        assert "Chart: revenue by region" in [e.text for e in orig]
        assert all(e.metadata.image_base64 is None for e in orig)
        orig_table = table.metadata.orig_elements[0]
        assert "<td>EMEA</td>" in orig_table.metadata.text_as_html
    else:
        assert chunks[0].metadata.orig_elements is None
        assert table.metadata.orig_elements is None


def test_chunking_also_applies_without_enrichment(monkeypatch, no_network):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    local_partition = Mock(return_value=[Title("Heading"), Text("a " * 300), Text("b " * 300)])
    monkeypatch.setattr(module, "partition", local_partition)
    monkeypatch.setattr(module, "LiteLLMClient", Mock(side_effect=AssertionError))

    chunks = partition_via_litellm(
        filename="document.pdf",
        api_key="key",
        model_name="vision",
        strategy="fast",
        chunking_strategy="basic",
        max_characters=800,
        include_orig_elements=True,
    )

    assert "max_characters" not in local_partition.call_args.kwargs
    assert all(len(c.text) <= 800 for c in chunks)
    assert len(chunks) == 2
    assert chunks[0].metadata.orig_elements is not None


def _on_page(element, page_number):
    element.metadata.page_number = page_number
    return element


def test_by_page_chunks_each_page_separately_with_the_basic_chunker(monkeypatch, no_network):
    import unstructured.partition.litellm as module

    elements = [
        Title("Untitled preamble"),  # -- no page number yet: joins the first page's group --
        _on_page(Title("Page one"), 1),
        _on_page(Text("a " * 50), 1),
        Text("loose footer"),  # -- no page number: stays with page 1 --
        _on_page(Text("b " * 30), 2),
        _on_page(Text("c " * 30), 2),
        _on_page(Text("d " * 30), 3),
        _on_page(Text("e " * 30), 2),  # -- back to page 2: new group, order preserved --
    ]
    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.PDF))
    local_partition = Mock(return_value=elements)
    monkeypatch.setattr(module, "partition", local_partition)

    chunks = partition_via_litellm(
        filename="document.pdf",
        api_key="key",
        model_name="vision",
        strategy="fast",
        chunking_strategy="by_page",
        max_characters=400,
        combine_text_under_n_chars=10,  # -- by_title-only option: ignored, as for basic --
        include_orig_elements=True,
    )

    assert "chunking_strategy" not in local_partition.call_args.kwargs
    assert "max_characters" not in local_partition.call_args.kwargs
    assert all(len(c.text) <= 400 for c in chunks)
    pages = [{o.metadata.page_number for o in c.metadata.orig_elements} - {None} for c in chunks]
    assert all(len(p) == 1 for p in pages)
    assert [p.pop() for p in pages] == [1, 2, 3, 2]
    assert chunks[0].text.startswith("Untitled preamble")
    assert chunks[0].text.endswith("loose footer")
    # -- 60 + 60 characters on page 2 would fit with the page-3 text, but never cross pages --
    assert [len(c.metadata.orig_elements) for c in chunks] == [4, 2, 1, 1]


def test_by_page_without_page_numbers_chunks_as_one_group(monkeypatch, no_network):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.TXT))
    monkeypatch.setattr(module, "partition", Mock(return_value=[Text("one"), Text("two")]))

    chunks = partition_via_litellm(
        filename="file.txt",
        api_key="key",
        model_name="vision",
        chunking_strategy="by_page",
        max_characters=800,
    )

    assert [c.text for c in chunks] == ["one\n\ntwo"]


def test_by_page_validates_basic_options_before_partitioning(monkeypatch):
    import unstructured.partition.litellm as module

    local_partition = Mock()
    monkeypatch.setattr(module, "partition", local_partition)
    with pytest.raises(ValueError, match="max_characters"):
        partition_via_litellm(
            filename="document.pdf",
            api_key="key",
            model_name="vision",
            chunking_strategy="by_page",
            max_characters=0,
        )
    local_partition.assert_not_called()


def test_chunking_kwargs_without_strategy_are_dropped(monkeypatch):
    import unstructured.partition.litellm as module

    monkeypatch.setattr(module, "detect_filetype", Mock(return_value=FileType.TXT))
    local_partition = Mock(return_value=[Text("one"), Text("two")])
    monkeypatch.setattr(module, "partition", local_partition)

    elements = partition_via_litellm(
        filename="file.txt", api_key="key", model_name="vision", max_characters=800
    )

    assert [e.text for e in elements] == ["one", "two"]
    assert "max_characters" not in local_partition.call_args.kwargs


@pytest.mark.parametrize(
    ("chunking_kwargs", "match"),
    [
        ({"chunking_strategy": "by_magic"}, "unrecognized chunking strategy"),
        ({"chunking_strategy": "by_title", "max_characters": 0}, "max_characters"),
    ],
)
def test_invalid_chunking_fails_before_partitioning_or_gateway(monkeypatch, chunking_kwargs, match):
    import unstructured.partition.litellm as module

    local_partition = Mock()
    monkeypatch.setattr(module, "partition", local_partition)
    client_cls = Mock()
    monkeypatch.setattr(module, "LiteLLMClient", client_cls)
    with pytest.raises(ValueError, match=match):
        partition_via_litellm(
            filename="document.pdf", api_key="key", model_name="vision", **chunking_kwargs
        )
    local_partition.assert_not_called()
    client_cls.assert_not_called()


def test_real_auto_partition_routes_pdf_before_enrichment(monkeypatch):
    from unstructured.partition import auto

    local_partition = Mock(
        return_value=[
            Table(
                "local",
                metadata=ElementMetadata(
                    image_base64="abc", image_mime_type="image/jpeg", page_number=1
                ),
            )
        ]
    )
    monkeypatch.setattr(auto._PartitionerLoader, "get", lambda self, file_type: local_partition)
    monkeypatch.setattr(
        LiteLLMClient,
        "post",
        Mock(return_value=vision_response({"table_html": "<table><tr><td>ok</td></tr></table>"})),
    )
    elements = partition_via_litellm(
        filename="example-docs/pdf/loremipsum-flat.pdf",
        api_key="key",
        model_name="vision",
        element_types=("Table",),
    )
    assert elements[0].text == "ok"
    assert elements[0].metadata.filetype == "application/pdf"
    assert local_partition.call_args.kwargs["strategy"] == "hi_res"
    assert local_partition.call_args.kwargs["extract_image_block_to_payload"] is True
