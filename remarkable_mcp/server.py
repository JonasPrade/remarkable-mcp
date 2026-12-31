"""
reMarkable MCP Server initialization.
"""

import logging
import os
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from ipaddress import ip_address
from typing import AsyncIterator
from urllib.parse import quote, unquote

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings

from remarkable_mcp.extract import get_ocr_backend

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class RemarkableMCP(MCPServer):
    """Custom MCP server that handles VS Code's URI quirks.

    VS Code:
    - Appends ?version=... to resource URIs for cache busting
    - May send URIs with spaces or URL-encoded (%20)

    Pydantic's AnyUrl stores URIs with URL-encoded paths, so we need to
    normalize incoming URIs to match.
    """

    async def read_resource(self, uri, context: Context | None = None):
        """Read a resource, normalizing the URI for lookup.

        Handles:
        - Query parameters: ?version=timestamp -> stripped
        - Spaces in path: encode to %20 to match stored URIs
        """
        uri_str = str(uri)

        # Strip query parameters (e.g., ?version=1764625282944)
        if "?" in uri_str:
            uri_str = uri_str.split("?")[0]
            logger.debug("Stripped query params from resource URI")

        # Normalize path encoding - Pydantic AnyUrl stores with %20 for spaces
        # VS Code may send either spaces or %20, so normalize to %20
        if ":///" in uri_str:
            scheme_end = uri_str.index(":///") + 4
            scheme = uri_str[:scheme_end]
            path = uri_str[scheme_end:]

            # First decode any existing encoding, then re-encode consistently
            # This handles both "November 2025" and "November%202025" inputs
            decoded_path = unquote(path)
            # quote with safe='/' preserves path separators but encodes spaces
            encoded_path = quote(decoded_path, safe="/:")
            uri_str = scheme + encoded_path
            logger.debug(f"Normalized resource URI path: {path} -> {encoded_path}")

        return await super().read_resource(uri_str, context)


def _build_instructions() -> str:
    """Build server instructions based on current configuration."""
    # Check environment
    ssh_mode = os.environ.get("REMARKABLE_USE_SSH", "").lower() in ("1", "true", "yes")
    usb_web_mode = os.environ.get("REMARKABLE_USE_USB_WEB", "").lower() in (
        "1",
        "true",
        "yes",
    )
    local_dir_mode = os.environ.get("REMARKABLE_USE_LOCAL_DIR", "").lower() in (
        "1",
        "true",
        "yes",
    ) or bool(os.environ.get("REMARKABLE_LOCAL_DIR"))
    has_google_vision = bool(os.environ.get("GOOGLE_VISION_API_KEY"))
    ocr_backend = get_ocr_backend()

    read_only_mode = os.environ.get("REMARKABLE_READ_ONLY", "").lower() in (
        "1",
        "true",
        "yes",
    )
    # Local-directory mode is unconditionally read-only (the folder is the
    # desktop app's private sync cache).
    write_mode = not read_only_mode and not local_dir_mode

    # Clients cut long instructions (Claude Code after 4,096 characters), so rules
    # that prevent damage come first and anything the tool descriptions already
    # say (parameters, examples) stays out. test_server.py guards the length.
    if write_mode:
        instructions = """# reMarkable MCP Server

Find, read, search, export and write documents on your reMarkable tablet.

## Safety
"""
        if usb_web_mode and not ssh_mode:
            instructions += """- Only uploads are available over USB web (PDF/EPUB, or Markdown
  rendered as a PDF). They go to the root folder and tags are ignored; mkdir,
  move, rename and delete require SSH mode.
"""
        elif ssh_mode:
            instructions += """- `remarkable_delete` is destructive and immediate: confirm with the
  user first.
- Writes change the tablet's filesystem. Verify them with `remarkable_browse`.
- Concurrent writes share one xochitl refresh. For explicit batches, pass
  `defer_restart=True` to each write (or set `REMARKABLE_DEFER_RESTART=1`) and
  call `remarkable_refresh` once at the end.
"""
        else:
            instructions += """- `remarkable_delete` is destructive: confirm with the user first.
- `replace=True` on uploads refuses to replace a document that has handwriting
  unless `force_replace=True`; replaced versions go to the trash.
- Writes sync to all devices. Verify them with `remarkable_browse`.
- To upload a file you generated, prefer `remarkable_upload_link` when it is
  listed, else `remarkable_upload_base64` for small files. `remarkable_upload`
  only takes a path that already exists on the server.
"""
        instructions += "- The server option `--read-only` disables all write tools.\n"
    else:
        instructions = """# reMarkable MCP Server

Find, read, search and export documents from your reMarkable tablet. All tablet
and library operations are read-only.
"""

    # OCR behavior depends on configuration
    uses_google_vision = ocr_backend == "google" or (ocr_backend == "auto" and has_google_vision)
    if uses_google_vision:
        instructions += """
## Handwriting (OCR: Google Vision)
Pass `include_ocr=True` to extract handwriting. Google Vision runs first and
falls back to local Tesseract if it is unavailable or detects no text.
"""
    else:
        instructions += """
## Handwriting (OCR: Tesseract)
Pass `include_ocr=True` to extract handwriting. Local Tesseract is poor at
handwriting, so check important passages against `remarkable_image`. Better
results need GOOGLE_VISION_API_KEY with REMARKABLE_OCR_BACKEND=auto or google.
"""

    instructions += """
## Reading
- Find documents with `remarkable_browse(query=...)` or `remarkable_recent`, then
  open them with `remarkable_read`.
- Long documents are paginated: while `more` is true, request `next_page`. Use
  `grep` to go straight to a passage.
- Use `remarkable_image` for sketches, diagrams and anything text extraction misses.
- `remarkable_export` returns a temporary PDF or Markdown link that expires after
  15 minutes; it never modifies the tablet.
- Resources give direct access: `remarkable:///{path}.txt` (full text) and
  `remarkableimg:///{path}.page-{N}.png` (notebook pages).
"""

    # Transport-specific reading notes
    if local_dir_mode or ssh_mode:
        instructions += """- `content_type` of `remarkable_read`: `"text"` (default, source text
  plus annotations), `"raw"` (only the original PDF/EPUB text), `"annotations"` (only
  typed text, highlights and OCR).
"""
    if local_dir_mode:
        instructions += """
## Connection: Local Directory Mode
Reads the desktop app's sync folder, offline. It is only as fresh as the desktop
app's last sync, so keep the app running and signed in.
"""
    elif ssh_mode:
        instructions += """- `remarkableraw:///{path}.pdf` or `.epub` returns the original file.

## Connection: SSH Mode
Connected directly to the tablet.
"""
    elif usb_web_mode:
        instructions += """
## Connection: USB Web Mode
Connected through the tablet's USB web interface.
"""
    else:
        instructions += """
## Connection: Cloud Mode
Connected via the reMarkable Cloud API. Raw PDF/EPUB files and
`content_type="raw"` need SSH mode (`uvx remarkable-mcp --ssh`).
"""

    return instructions


@asynccontextmanager
async def lifespan(app: MCPServer) -> AsyncIterator[None]:
    """Lifespan context manager for the MCP server."""
    import asyncio
    import os

    # Import here to avoid circular imports
    from remarkable_mcp.resources import (
        _is_ssh_mode,
        load_all_documents_sync,
        start_background_loader,
        stop_background_loader,
    )

    task = None
    ssh_mode = _is_ssh_mode()
    logger.info(f"REMARKABLE_USE_SSH env: {os.environ.get('REMARKABLE_USE_SSH')}")
    logger.info(f"SSH mode detected: {ssh_mode}")

    if ssh_mode:
        # SSH mode: load documents in the background so we do NOT block the MCP
        # initialize handshake. Tools query the device live, so they work before
        # the load finishes; this load only pre-populates browsable resources.
        logger.info("SSH mode: starting background document load...")

        async def _ssh_background_load():
            loop = asyncio.get_event_loop()
            try:
                await loop.run_in_executor(None, load_all_documents_sync)
                logger.info("SSH mode: documents loaded")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"SSH mode: failed to load documents on startup: {e}")
                logger.warning("Server will start, but tools will show connection errors")

        task = asyncio.create_task(_ssh_background_load())
    else:
        # Cloud/USB/local-directory mode: load in background to not block startup
        logger.info("Cloud/USB/local-directory mode: starting background loader...")
        task = start_background_loader()

    try:
        yield
    finally:
        # Stop background loader on shutdown (if running)
        await stop_background_loader(task)
        from remarkable_mcp.api import close_device_client
        from remarkable_mcp.export_resources import cleanup_export_resources

        await close_device_client()
        cleanup_export_resources()


try:
    _SERVER_VERSION = version("remarkable-mcp")
except PackageNotFoundError:
    _SERVER_VERSION = ""

# One MCPServer serves modern 2026-07-28 requests and legacy initialize/session
# clients concurrently. reMarkable credentials and transport selection remain
# process configuration; MCP HTTP authorization headers are intentionally unused.
mcp = RemarkableMCP(
    "remarkable",
    instructions=_build_instructions(),
    version=_SERVER_VERSION,
    lifespan=lifespan,
)

# Import tools, resources, and prompts to register them
from remarkable_mcp import (  # noqa: E402
    prompts,  # noqa: F401
    resources,  # noqa: F401
    tools,  # noqa: F401
)

# Conditionally register write tools when enabled.
# Write works in three transports: cloud (default), SSH, and USB web.
# Cloud and SSH support the full set (upload/mkdir/move/rename/delete); the USB
# web interface only supports upload, so only that tool registers in USB mode
# (see the per-tool gating in write_tools.register_write_tools). Local-directory
# mode is strictly read-only and registers no write tools.
from remarkable_mcp import write_tools as _write_tools  # noqa: E402

if _write_tools.write_enabled():
    _write_tools.register_write_tools()

# Plain HTTPS download links for temporary exports (only with REMARKABLE_PUBLIC_URL).
from remarkable_mcp.file_links import register_download_route  # noqa: E402

register_download_route()

# Register the interactive MCP App canvas (remarkable_canvas + ui:// resource).
# There is no feature flag: app-capable clients (those advertising the MCP Apps
# UI extension at initialize) open an interactive viewer, while other clients
# ignore the UI metadata and receive the rendered page as an embedded image.
from remarkable_mcp import app_canvas as _app_canvas  # noqa: E402

_app_canvas.register_app_tools()


def _transport_security_for_host(host: str) -> TransportSecuritySettings:
    """Build a strict Host/Origin allowlist for the actual HTTP bind address."""
    normalized = host.strip().strip("[]")
    if normalized in ("0.0.0.0", "::"):
        raise ValueError("Wildcard HTTP bind addresses are not supported; use a concrete address.")
    if normalized in _LOOPBACK_HOSTS:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=[
                "http://127.0.0.1:*",
                "http://localhost:*",
                "http://[::1]:*",
            ],
        )

    try:
        address = ip_address(normalized)
    except ValueError:
        authority = normalized
    else:
        authority = f"[{normalized}]" if address.version == 6 else normalized

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[authority, f"{authority}:*"],
        allowed_origins=[
            f"http://{authority}",
            f"http://{authority}:*",
            f"https://{authority}",
            f"https://{authority}:*",
        ],
    )


def run(
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
):
    """Run the MCP server over stdio or Streamable HTTP."""
    if transport == "streamable-http":
        mcp.run(
            transport=transport,
            host=host,
            port=port,
            # No per-client session state: the device queue and cloud client are
            # process-wide, so a restart must not invalidate client sessions.
            stateless_http=True,
            transport_security=_transport_security_for_host(host),
        )
        return
    mcp.run(transport=transport)
