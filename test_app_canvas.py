"""Tests for the interactive canvas app (remarkable_mcp/app_canvas.py).

All fixtures are built in-test (PyMuPDF PDFs, rmscene v6 .rm files, zipped
document archives); the reMarkable client is mocked. No cloud access.
"""

import base64
import io
import json
import zipfile
from unittest.mock import AsyncMock, Mock, patch

import pytest
from mcp import Client, types
from mcp.client import advertise

from remarkable_mcp.app_canvas import CANVAS_RESOURCE_URI, PREVIEW_MAX_EDGE
from remarkable_mcp.capabilities import APP_UI_EXTENSION_ID, APP_UI_MIME
from remarkable_mcp.server import mcp

# --------------------------------------------------------------------------
# Fixture builders
# --------------------------------------------------------------------------

DOC_ID = "doc-1"


def _make_pdf(pages: int, text: str = "Hello canvas") -> bytes:
    """A small PDF with large visible text on every page."""
    import fitz

    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=595, height=842)  # A4 points
        page.insert_text((60, 200), f"{text} {i + 1}", fontsize=48)
        page.draw_rect(fitz.Rect(60, 300, 535, 500), color=(0, 0, 0), fill=(0, 0, 0))
    data = doc.tobytes()
    doc.close()
    return data


def _make_rm_bytes() -> bytes:
    """Minimal v6 .rm page with one long, thick pen line (visible ink)."""
    import uuid

    from rmscene import scene_items as si
    from rmscene.crdt_sequence import CrdtSequenceItem
    from rmscene.scene_stream import (
        AuthorIdsBlock,
        MigrationInfoBlock,
        PageInfoBlock,
        SceneLineItemBlock,
        SceneTreeBlock,
        TreeNodeBlock,
        write_blocks,
    )
    from rmscene.tagged_block_common import CrdtId

    points = [
        si.Point(x=float(x), y=float(300 + x // 2), speed=0, direction=0, width=20, pressure=200)
        for x in range(-500, 501, 25)
    ]
    line = si.Line(
        color=si.PenColor.BLACK,
        tool=si.Pen.FINELINER_2,
        points=points,
        thickness_scale=4.0,
        starting_length=0.0,
    )
    node_id = CrdtId(0, 11)
    blocks = [
        AuthorIdsBlock(author_uuids={1: uuid.uuid4()}),
        MigrationInfoBlock(migration_id=CrdtId(0, 1), is_device=True),
        PageInfoBlock(loads_count=1, merges_count=0, text_chars_count=0, text_lines_count=0),
        SceneTreeBlock(
            tree_id=node_id, node_id=CrdtId(0, 0), is_update=True, parent_id=CrdtId(0, 0)
        ),
        TreeNodeBlock(group=si.Group(node_id=node_id)),
        SceneLineItemBlock(
            parent_id=node_id,
            item=CrdtSequenceItem(
                item_id=CrdtId(0, 12),
                left_id=CrdtId(0, 0),
                right_id=CrdtId(0, 0),
                deleted_length=0,
                value=line,
            ),
        ),
    ]
    buf = io.BytesIO()
    write_blocks(buf, blocks)
    return buf.getvalue()


def _make_doc_zip(
    pages: int,
    *,
    pdf: bytes | None = None,
    ink_pages: tuple = (),
    file_type: str = "notebook",
) -> bytes:
    """Zip a document archive: <id>.content (cPages), optional <id>.pdf, .rm per inked page."""
    entries = []
    for i in range(pages):
        entry = {"id": f"page-{i + 1}"}
        if pdf is not None:
            entry["redir"] = {"value": i}
        entries.append(entry)
    content = {"fileType": file_type, "formatVersion": 2, "cPages": {"pages": entries}}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(f"{DOC_ID}.content", json.dumps(content))
        if pdf is not None:
            zf.writestr(f"{DOC_ID}.pdf", pdf)
        rm = _make_rm_bytes() if ink_pages else None
        for n in ink_pages:
            zf.writestr(f"{DOC_ID}/page-{n}.rm", rm)
    return out.getvalue()


def _notebook_zip(pages: int) -> bytes:
    return _make_doc_zip(pages, ink_pages=tuple(range(1, pages + 1)))


def _typed_pdf_zip(pages: int) -> bytes:
    return _make_doc_zip(pages, pdf=_make_pdf(pages), file_type="pdf")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _document(name: str = "Doc") -> Mock:
    doc = Mock()
    doc.VissibleName = name
    doc.ID = DOC_ID
    doc.Parent = ""
    doc.is_folder = False
    doc.is_cloud_archived = False
    doc.tags = []
    doc.ModifiedClient = None
    return doc


def _patch_client(monkeypatch, zip_bytes: bytes, name: str = "Doc", raw_pdf=None):
    """Mock the reMarkable client so the canvas downloads ``zip_bytes``."""
    import remarkable_mcp.api as api
    import remarkable_mcp.extract as extract

    client = Mock()
    client.get_meta_items.return_value = [_document(name)]
    client.download.return_value = zip_bytes
    monkeypatch.setattr(api, "get_rmapi", lambda: client)
    monkeypatch.setattr(api, "get_active_transport", lambda: "cloud")
    monkeypatch.setattr(api, "download_raw_file", lambda c, d, ext: raw_pdf)
    monkeypatch.setattr(extract, "get_background_color", lambda: "#FFFFFF")
    return client


def _decode_data_uri(uri: str):
    from PIL import Image

    header, b64 = uri.split(",", 1)
    mime = header[len("data:") : -len(";base64")]
    data = base64.b64decode(b64)
    return mime, data, Image.open(io.BytesIO(data))


def _ink_pixels(img, threshold: int = 200) -> int:
    """Number of pixels darker than ``threshold`` (i.e. not paper)."""
    gray = img.convert("L")
    return sum(gray.histogram()[:threshold])


def _assert_not_blank(img, minimum: int = 500):
    assert _ink_pixels(img) > minimum, "rendered page is blank"


def _without_background_loader():
    return (
        patch("remarkable_mcp.resources.start_background_loader", return_value=None),
        patch("remarkable_mcp.resources.stop_background_loader", new_callable=AsyncMock),
    )


def _app_client(**kwargs) -> Client:
    return Client(
        mcp, extensions=[advertise(APP_UI_EXTENSION_ID, {"mimeTypes": [APP_UI_MIME]})], **kwargs
    )


# --------------------------------------------------------------------------
# Rendering: PDFs (regression for the blank-page bug) and notebooks
# --------------------------------------------------------------------------


class TestCanvasRendering:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("pages,page", [(1, 1), (10, 1), (10, 7)])
    async def test_typed_pdf_renders_pdf_not_blank(self, monkeypatch, pages, page):
        """A typed PDF (no .rm files) must show the PDF, not a blank stroke page."""
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _typed_pdf_zip(pages))
        result = await _render_canvas_page("Doc", page, None, full_resolution=True)

        assert isinstance(result, types.CallToolResult), result
        sc = result.structured_content
        assert sc["total_pages"] == pages
        assert sc["page"] == page
        assert sc["file_type"] == "pdf"
        assert sc["render_source"] == "pdf"
        _, _, img = _decode_data_uri(sc["image_data_uri"])
        # The PDF's filled 475x200 pt rectangle alone is far above this.
        _assert_not_blank(img, minimum=50_000)

    @pytest.mark.asyncio
    async def test_annotated_pdf_composites_pdf_and_ink(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        zip_bytes = _make_doc_zip(2, pdf=_make_pdf(2), ink_pages=(1,), file_type="pdf")
        _patch_client(monkeypatch, zip_bytes)

        annotated = await _render_canvas_page("Doc", 1, None, full_resolution=True)
        plain = await _render_canvas_page("Doc", 2, None, full_resolution=True)

        assert annotated.structured_content["render_source"] == "merged"
        assert plain.structured_content["render_source"] == "pdf"
        _, _, a_img = _decode_data_uri(annotated.structured_content["image_data_uri"])
        _, _, p_img = _decode_data_uri(plain.structured_content["image_data_uri"])
        _assert_not_blank(a_img, minimum=50_000)
        # The ink adds dark pixels on top of the (identical-layout) PDF page.
        assert _ink_pixels(a_img) > _ink_pixels(p_img) + 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pages,page", [(1, 1), (10, 10)])
    async def test_notebook_handwriting(self, monkeypatch, pages, page):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(pages))
        result = await _render_canvas_page("Doc", page, None)

        sc = result.structured_content
        assert sc["render_source"] == "strokes"
        assert sc["total_pages"] == pages
        assert sc["file_type"] == "notebook"
        assert isinstance(sc["paper_size"], list) and len(sc["paper_size"]) == 2
        _, _, img = _decode_data_uri(sc["image_data_uri"])
        _assert_not_blank(img, minimum=100)

    @pytest.mark.asyncio
    async def test_blank_notebook_page(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        # page 2 is in cPages but has no .rm file
        _patch_client(monkeypatch, _make_doc_zip(2, ink_pages=(1,)))
        result = await _render_canvas_page("Doc", 2, None)

        sc = result.structured_content
        assert sc["render_source"] == "strokes"
        assert sc["paper_size"] is not None
        _, _, img = _decode_data_uri(sc["image_data_uri"])
        assert _ink_pixels(img) == 0

    @pytest.mark.asyncio
    async def test_pdf_merge_failure_falls_back_to_existing_chain(self, monkeypatch):
        import remarkable_mcp.extract as extract
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _typed_pdf_zip(1))
        monkeypatch.setattr(
            extract,
            "render_merged_page_from_document_zip",
            lambda *a, **k: (None, "Compositing failed"),
        )
        result = await _render_canvas_page("Doc", 1, None)
        # Falls back to the old full-page path (which renders a page).
        assert isinstance(result, types.CallToolResult)
        assert result.structured_content["render_source"] == "strokes"


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class TestCanvasErrors:
    @pytest.mark.asyncio
    async def test_document_not_found(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        result = await _render_canvas_page("Missing", 1, None)
        assert json.loads(result)["_error"]["type"] == "document_not_found"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("page", [0, 4])
    async def test_page_out_of_range(self, monkeypatch, page):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _typed_pdf_zip(3))
        result = await _render_canvas_page("Doc", page, None)
        assert json.loads(result)["_error"]["type"] == "page_out_of_range"

    @pytest.mark.asyncio
    async def test_render_failure(self, monkeypatch):
        import remarkable_mcp.extract as extract
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        monkeypatch.setattr(
            extract, "render_page_full_page_from_document_zip", lambda *a, **k: None
        )
        result = await _render_canvas_page("Doc", 1, None)
        assert json.loads(result)["_error"]["type"] == "render_failed"

    @pytest.mark.asyncio
    async def test_unexpected_exception_is_wrapped(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        client = _patch_client(monkeypatch, _notebook_zip(1))
        client.download.side_effect = RuntimeError("boom")
        result = await _render_canvas_page("Doc", 1, None)
        assert json.loads(result)["_error"]["type"] == "canvas_failed"


# --------------------------------------------------------------------------
# Image size / preview contract
# --------------------------------------------------------------------------


class TestCanvasImagePayload:
    @pytest.mark.asyncio
    async def test_preview_is_capped_and_contract_keys_present(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        result = await _render_canvas_page("Doc", 1, None)
        sc = result.structured_content

        for key in (
            "document",
            "document_name",
            "page",
            "total_pages",
            "image_data_uri",
            "png_data_uri",
            "image_mime",
            "image_bytes",
            "image_width_px",
            "image_height_px",
            "full_resolution",
            "page_width_px",
            "page_height_px",
            "paper_size",
            "render_source",
            "render_note",
            "file_type",
            "transport",
            "write_mode",
            "writable",
        ):
            assert key in sc, key
        assert "page_text" not in sc  # only with include_text

        assert sc["png_data_uri"] == sc["image_data_uri"]
        assert sc["full_resolution"] is False
        mime, data, img = _decode_data_uri(sc["image_data_uri"])
        assert mime == sc["image_mime"] in ("image/png", "image/jpeg")
        assert len(data) == sc["image_bytes"]
        assert img.size == (sc["image_width_px"], sc["image_height_px"])
        assert max(img.size) <= PREVIEW_MAX_EDGE
        # page_* keeps the full render size, larger than the preview.
        assert max(sc["page_width_px"], sc["page_height_px"]) > PREVIEW_MAX_EDGE

    @pytest.mark.asyncio
    async def test_full_resolution_flag(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        preview = await _render_canvas_page("Doc", 1, None)
        full = await _render_canvas_page("Doc", 1, None, full_resolution=True)

        sp, sf = preview.structured_content, full.structured_content
        assert sf["full_resolution"] is True
        assert sf["image_mime"] == "image/png"
        assert (sf["image_width_px"], sf["image_height_px"]) == (
            sf["page_width_px"],
            sf["page_height_px"],
        )
        assert sp["image_bytes"] < sf["image_bytes"]

    def test_encode_small_image_is_not_upscaled(self):
        from PIL import Image

        from remarkable_mcp.app_canvas import _encode_page_image

        buf = io.BytesIO()
        Image.new("RGB", (40, 60), "white").save(buf, "PNG")
        enc = _encode_page_image(buf.getvalue(), full_resolution=False)
        assert (enc["width"], enc["height"]) == (40, 60)

    def test_encode_garbage_falls_back_to_original(self):
        from remarkable_mcp.app_canvas import _encode_page_image

        enc = _encode_page_image(b"not an image", full_resolution=False)
        assert enc["bytes"] == b"not an image"
        assert enc["mime"] == "image/png"


# --------------------------------------------------------------------------
# Content split for app vs non-app clients
# --------------------------------------------------------------------------


class TestCanvasContent:
    @pytest.mark.asyncio
    async def test_non_app_ctx_none_embeds_png(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        result = await _render_canvas_page("Doc", 1, None)
        embedded = [c for c in result.content if isinstance(c, types.EmbeddedResource)]
        assert len(embedded) == 1
        assert embedded[0].resource.mime_type == "image/png"
        text = result.content[0].text
        assert "attached" in text
        assert "interactive canvas" not in text

    @pytest.mark.asyncio
    async def test_app_capable_fake_ctx_has_no_image(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        ctx = Mock()
        ctx.client_capabilities = types.ClientCapabilities(
            extensions={APP_UI_EXTENSION_ID: {"mimeTypes": [APP_UI_MIME]}}
        )
        result = await _render_canvas_page("Doc", 1, ctx)
        assert all(isinstance(c, types.TextContent) for c in result.content)
        assert "interactive canvas" in result.content[0].text
        assert result.structured_content["image_data_uri"].startswith("data:image/")

    @pytest.mark.asyncio
    async def test_client_roundtrip_app_vs_plain(self, monkeypatch):
        _patch_client(monkeypatch, _notebook_zip(1))
        start, stop = _without_background_loader()
        with start, stop:
            async with Client(mcp) as plain, _app_client() as app:
                r_plain = await plain.call_tool("remarkable_canvas", {"document": "Doc"})
                r_app = await app.call_tool("remarkable_canvas", {"document": "Doc"})

        assert not r_plain.is_error and not r_app.is_error
        assert any(isinstance(c, types.EmbeddedResource) for c in r_plain.content)
        assert not any(isinstance(c, types.EmbeddedResource) for c in r_app.content)
        assert (
            r_app.structured_content["image_data_uri"]
            == (r_plain.structured_content["image_data_uri"])
        )


# --------------------------------------------------------------------------
# App-only page tool
# --------------------------------------------------------------------------


class TestCanvasPageTool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", [None, "legacy"])
    async def test_visibility_and_meta_in_tools_list(self, mode):
        start, stop = _without_background_loader()
        kwargs = {} if mode is None else {"mode": mode}
        with start, stop:
            async with Client(mcp, **kwargs) as client:
                tools = {t.name: t for t in (await client.list_tools()).tools}

        page_tool = tools["remarkable_canvas_page"]
        assert page_tool.meta["ui"] == {"resourceUri": CANVAS_RESOURCE_URI, "visibility": ["app"]}
        assert page_tool.annotations.read_only_hint is True
        assert page_tool.output_schema is None
        assert tools["remarkable_canvas"].meta["ui"]["visibility"] == ["model", "app"]

    @pytest.mark.asyncio
    async def test_content_is_text_only_and_full_resolution(self, monkeypatch):
        _patch_client(monkeypatch, _notebook_zip(3))
        start, stop = _without_background_loader()
        with start, stop:
            async with Client(mcp) as client:
                result = await client.call_tool(
                    "remarkable_canvas_page",
                    {"document": "Doc", "page": 3, "full_resolution": True},
                )
        assert not result.is_error
        assert all(isinstance(c, types.TextContent) for c in result.content)
        sc = result.structured_content
        assert sc["page"] == 3 and sc["full_resolution"] is True
        assert sc["image_mime"] == "image/png"

    @pytest.mark.asyncio
    async def test_include_text_pdf_layer(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _typed_pdf_zip(10))
        result = await _render_canvas_page("Doc", 4, None, embed_image=False, include_text=True)
        sc = result.structured_content
        assert sc["text_source"] == "pdf"
        assert "Hello canvas 4" in sc["page_text"]
        assert sc["page_highlights"] == []
        assert "text_error" not in sc

    @pytest.mark.asyncio
    async def test_include_text_handwriting_without_ocr(self, monkeypatch):
        from remarkable_mcp.app_canvas import _render_canvas_page

        _patch_client(monkeypatch, _notebook_zip(1))
        result = await _render_canvas_page("Doc", 1, None, include_text=True)
        sc = result.structured_content
        assert sc["text_source"] == "none"
        assert sc["page_text"] == ""

    @pytest.mark.asyncio
    async def test_include_ocr_uses_page_ocr(self, monkeypatch):
        import remarkable_mcp.app_canvas as app_canvas

        _patch_client(monkeypatch, _notebook_zip(1))
        monkeypatch.setattr(app_canvas, "_ocr_page_png", lambda png: "handwritten words")
        result = await app_canvas._render_canvas_page(
            "Doc", 1, None, include_text=True, include_ocr=True
        )
        sc = result.structured_content
        assert sc["text_source"] == "ocr"
        assert sc["page_text"] == "handwritten words"

    @pytest.mark.asyncio
    async def test_text_failure_keeps_image(self, monkeypatch):
        import remarkable_mcp.app_canvas as app_canvas

        _patch_client(monkeypatch, _notebook_zip(1))

        def _boom(*a, **k):
            raise ValueError("bad page")

        monkeypatch.setattr(app_canvas, "_extract_page_text", _boom)
        result = await app_canvas._render_canvas_page("Doc", 1, None, include_text=True)
        assert isinstance(result, types.CallToolResult)
        sc = result.structured_content
        assert "bad page" in sc["text_error"]
        assert sc["page_text"] is None
        assert sc["image_data_uri"].startswith("data:image/")


# --------------------------------------------------------------------------
# Server capability + UI resource metadata
# --------------------------------------------------------------------------


class TestCanvasCapabilityAndResource:
    @pytest.mark.asyncio
    async def test_modern_server_advertises_ui_extension(self):
        start, stop = _without_background_loader()
        with start, stop:
            async with Client(mcp) as client:
                caps = client.server_capabilities
        assert caps.extensions is not None
        assert APP_UI_EXTENSION_ID in caps.extensions

    def test_initialization_options_carry_ui_extension(self):
        # What a legacy (2025-11-25) initialize is built from. The 2025-11-25
        # wire schema has no ServerCapabilities.extensions field, so the SDK
        # drops it on the legacy wire; the server-side value is still set.
        caps = mcp._lowlevel_server.create_initialization_options().capabilities
        assert APP_UI_EXTENSION_ID in (caps.extensions or {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", [None, "legacy"])
    async def test_ui_resource_meta_on_list_and_read(self, mode):
        start, stop = _without_background_loader()
        kwargs = {} if mode is None else {"mode": mode}
        with start, stop:
            async with Client(mcp, **kwargs) as client:
                listed = await client.list_resources()
                read = await client.read_resource(CANVAS_RESOURCE_URI)

        res = next(r for r in listed.resources if str(r.uri) == CANVAS_RESOURCE_URI)
        assert res.mime_type == APP_UI_MIME
        assert res.meta == {"ui": {"prefersBorder": False}}

        content = read.contents[0]
        assert content.mime_type == APP_UI_MIME
        assert content.meta == {"ui": {"prefersBorder": False}}
        assert "csp" not in content.meta["ui"]
        assert content.text.lstrip().lower().startswith("<!doctype html>")
