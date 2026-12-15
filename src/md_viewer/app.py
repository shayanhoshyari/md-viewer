"""The FastAPI app: static files and one route that serves every view."""

from __future__ import annotations

import codecs
import html
import json
import mimetypes
import os
import signal
import sys
import tempfile
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask

from md_viewer.config import ConfigError, find_config
from md_viewer.diff import render_diff
from md_viewer.highlight import pygments_css_text, render_source
from md_viewer.layout import CLIENT_JS, STYLE, directory_listing, page, resolve_safe, short_path, view_links
from md_viewer.markdown import LINE_OFFSET, note_targets, parse_markdown, render_markdown
from md_viewer.notes import NoteError, delete_note, set_note, version
from md_viewer.pdf import PDF_SETUP_HINT, render_pdf
from md_viewer.registry import live_servers, unregister
from md_viewer.scm import source_control_panel
from md_viewer.settings import Theme, save_settings


def looks_like_text(path: Path) -> bool:
    """No NUL byte and valid UTF-8 in the first 8 KB."""
    with path.open("rb") as file:
        head = file.read(8192)
    if b"\0" in head:
        return False
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
    except UnicodeDecodeError:
        return False
    return True


# Notes are written only from pages the viewer served on this machine.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class NoteDelete(BaseModel):
    """`DELETE /_notes`: remove the note on `block` of the file at `path`, as the page showed it."""

    path: str
    version: str
    block: int


class NoteSet(NoteDelete):
    """`PUT /_notes`: set the note on `block`, replacing the one it has."""

    quote: str = ""
    text: str


class FileWrite(BaseModel):
    """`PUT /_file`: replace the file at `path`, as the page showed it, with `text`."""

    path: str
    version: str
    text: str


class SettingsUpdate(BaseModel):
    """`POST /_settings`: the settings to change, kept for every server."""

    theme: Theme


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def loopback_host(request: Request) -> bool:
    """Host is a loopback name, not a rebound DNS name."""
    host = request.headers.get("host", "")
    return (host.rsplit(":", 1)[0] if not host.endswith("]") else host) in LOOPBACK_HOSTS


def same_origin(request: Request) -> bool:
    """Host is a loopback name and Origin is this same server."""
    return loopback_host(request) and request.headers.get("origin") == f"http://{request.headers.get('host', '')}"


def loopback_origin(origin: str) -> bool:
    """Origin is a page served over http from this machine, on any port."""
    try:
        parts = urlsplit(origin)
        _ = parts.port  # raises on a bad port
    except ValueError:
        return False
    hostname = parts.hostname or ""
    if ":" in hostname:
        hostname = f"[{hostname}]"
    return parts.scheme == "http" and hostname in LOOPBACK_HOSTS


def write_atomically(path: Path, text: str) -> None:
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as file:
            file.write(text)
        os.chmod(temp, path.stat().st_mode & 0o7777)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def apply_note(root: Path, note: NoteDelete) -> JSONResponse:
    target = markdown_target(root, note.path)
    if isinstance(target, JSONResponse):
        return target
    data = target.read_bytes()
    if version(data) != note.version:
        return error(409, "The file changed since this page loaded. Reload to see it.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return error(400, "the file is not UTF-8")
    try:
        tokens, env, source = parse_markdown(text)
        targets = note_targets(tokens, source, env[LINE_OFFSET])
        if not 0 <= note.block < len(targets):
            raise NoteError("no such block")
        block = targets[note.block][2]
        new = set_note(text, block, note.text, note.quote) if isinstance(note, NoteSet) else delete_note(text, block)
    except NoteError as exc:
        return error(400, str(exc))
    write_atomically(target, new)
    return JSONResponse({"version": version(new.encode("utf-8"))})


def markdown_target(root: Path, rel_path: str) -> Path | JSONResponse:
    """The existing markdown file a write names, or the error to answer with."""
    try:
        target = resolve_safe(root, rel_path)
    except HTTPException:
        return error(404, "not found")
    if not target.is_file():
        return error(404, "not found")
    if target.suffix.lower() != ".md":
        return error(400, "only markdown files can be written")
    return target


def apply_file(root: Path, write: FileWrite) -> JSONResponse:
    target = markdown_target(root, write.path)
    if isinstance(target, JSONResponse):
        return target
    data = target.read_bytes()
    if version(data) != write.version:
        return error(409, "The file changed on disk since this page loaded. Copy your text, reload and merge by hand.")
    try:
        old = data.decode("utf-8")
    except UnicodeDecodeError:
        return error(400, "the file is not UTF-8")
    text = write.text.replace("\r\n", "\n")
    first_end = old.find("\n")
    if first_end > 0 and old[first_end - 1] == "\r":
        text = text.replace("\n", "\r\n")
    write_atomically(target, text)
    return JSONResponse({"version": version(text.encode("utf-8"))})


def edit_body(target: Path, rel: Path) -> str:
    """The Edit view: a textarea with the file's source, saved by client.js."""
    data = target.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return '<div class="markdown-body"><p>This file is not UTF-8, so it can\'t be edited here.</p></div>'
    # The parser drops one newline right after <textarea>, so a file starting with a blank line keeps it.
    return (
        '<div class="edit-view"><div class="edit-bar">'
        '<button class="edit-save" type="button" title="Save (⌘S)">Save</button>'
        '<span class="edit-status"></span></div>'
        f'<textarea class="edit-text" data-path="{html.escape(rel.as_posix())}" data-version="{version(data)}"'
        f' spellcheck="false">\n{html.escape(text)}</textarea></div>'
    )


def exec_restart(server_id: str | None, argv: list[str]) -> None:
    """Replace this process with `argv`, after removing its registry entry."""
    if server_id is not None:
        unregister(server_id)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(argv[0], argv)


def stop_self() -> None:
    """Shut down as on `SIGTERM`: uvicorn finishes, the server unregisters and removes its logs."""
    os.kill(os.getpid(), signal.SIGTERM)


def create_app(root: Path, server_id: str | None = None, restart_argv: list[str] | None = None) -> FastAPI:
    """`server_id` is this server's registry id; without one, `/_servers` lists only this server.

    `restart_argv` is the command `POST /_restart` replaces the process with; without one, it answers 404.
    """
    # API docs live under the viewer's own `_` prefix; /docs and the like belong to the served folder.
    app = FastAPI(
        title="md-viewer",
        version=package_version("md-viewer"),
        docs_url="/_docs",
        redoc_url=None,
        openapi_url="/_openapi.json",
    )

    @app.exception_handler(ConfigError)
    def config_error(_: Request, exc: ConfigError) -> Response:
        return Response(str(exc), status_code=500, media_type="text/plain; charset=utf-8")

    @app.get("/_static/style.css", include_in_schema=False)
    def style() -> Response:
        return Response(STYLE, media_type="text/css")

    @app.get("/_static/pygments.css", include_in_schema=False)
    def pygments_css() -> Response:
        return Response(pygments_css_text(), media_type="text/css")

    @app.get("/_static/client.js", include_in_schema=False)
    def client() -> Response:
        return Response(CLIENT_JS, media_type="text/javascript")

    @app.get("/_whoami")
    def whoami() -> JSONResponse:
        return JSONResponse({"id": server_id, "root": str(root)})

    @app.get("/_servers")
    def servers() -> JSONResponse:
        found = [s for s in live_servers(server_id) if s.id != server_id] if server_id is not None else []
        listed = [{"root": s.root, "label": short_path(Path(s.root)), "url": s.url, "current": False} for s in found]
        listed.append({"root": str(root), "label": short_path(root), "url": "/", "current": True})
        return JSONResponse(sorted(listed, key=lambda s: s["root"]))

    @app.post("/_restart", status_code=202)
    def restart() -> JSONResponse:
        """Reload the code: the server re-executes itself on the same folder and port, after this answer."""
        if restart_argv is None:
            return error(404, "this server can't restart itself")
        return JSONResponse(
            {"restarting": True}, status_code=202, background=BackgroundTask(exec_restart, server_id, restart_argv)
        )

    @app.post("/_kill", status_code=202)
    def kill(request: Request) -> JSONResponse:
        """Stop this server, after this answer. Any page on this machine may ask, so another server's sidebar can."""
        origin = request.headers.get("origin")
        if not loopback_host(request) or (origin is not None and not loopback_origin(origin)):
            return error(403, "only pages on this machine may stop the server")
        if server_id is None:
            return error(404, "this server can't stop itself")
        headers = {"Access-Control-Allow-Origin": origin} if origin is not None else None
        return JSONResponse({"stopping": True}, status_code=202, headers=headers, background=BackgroundTask(stop_self))

    async def write_request[M: BaseModel](request: Request, model: type[M]) -> M | JSONResponse:
        """The write request's body, or the error to answer with."""
        if not same_origin(request):
            return error(403, "writes are accepted only from this viewer's own pages")
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            return error(415, "send JSON")
        try:
            return model.model_validate(json.loads(await request.body()))
        except (ValueError, ValidationError) as exc:
            return error(400, f"bad request: {exc}")

    def body_schema(model: type[BaseModel]) -> dict[str, Any]:
        # The body is read by hand, so the origin and JSON checks come first; this is for the docs.
        return {
            "requestBody": {"content": {"application/json": {"schema": model.model_json_schema()}}, "required": True}
        }

    @app.put("/_notes", openapi_extra=body_schema(NoteSet))
    async def set_note_route(request: Request) -> Response:
        """Set a block's note, replacing the one it has."""
        note = await write_request(request, NoteSet)
        return note if isinstance(note, JSONResponse) else apply_note(root, note)

    @app.delete("/_notes", openapi_extra=body_schema(NoteDelete))
    async def delete_note_route(request: Request) -> Response:
        """Remove a block's note."""
        note = await write_request(request, NoteDelete)
        return note if isinstance(note, JSONResponse) else apply_note(root, note)

    @app.put("/_file", openapi_extra=body_schema(FileWrite))
    async def write_file_route(request: Request) -> Response:
        """Replace a markdown file's text, from the Edit view."""
        write = await write_request(request, FileWrite)
        return write if isinstance(write, JSONResponse) else apply_file(root, write)

    @app.post("/_settings", openapi_extra=body_schema(SettingsUpdate))
    async def settings_route(request: Request) -> Response:
        """Save settings for every server, such as the theme."""
        update = await write_request(request, SettingsUpdate)
        if isinstance(update, JSONResponse):
            return update
        save_settings(update.model_dump())
        return JSONResponse(update.model_dump())

    @app.get("/{request_path:path}", include_in_schema=False)
    def serve(request: Request, request_path: str = "", view: str = "") -> Response:
        target = resolve_safe(root, request_path)
        if not target.exists():
            raise HTTPException(status_code=404)
        rel = target.relative_to(root)
        if target.is_dir():
            for index in ("README.md", "AGENTS.md"):
                if (target / index).exists():
                    href = "/" + quote((rel / index).as_posix())
                    return RedirectResponse(href)
            return HTMLResponse(page(root, rel.as_posix() or ".", directory_listing(root, target, rel), rel))
        is_markdown = target.suffix.lower() == ".md"
        binary = find_config(root).binary(target) or not looks_like_text(target)
        if binary and view != "diff":
            # Served as-is for the browser to show or download. The diff stays in the viewer, so the
            # source control panel's links don't download.
            media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return Response(target.read_bytes(), media_type=media_type)
        if view == "raw":
            return Response(target.read_bytes(), media_type="text/plain; charset=utf-8")
        if view == "diff":
            views = view_links(rel, "diff", markdown=is_markdown, text=not binary)
            diff = render_diff(target, request.query_params, markdown=is_markdown, binary=binary)
            panel = ""
            if diff.repo is not None and diff.request is not None:
                panel = source_control_panel(diff.repo, root, target, diff.request, diff.selection)
            return HTMLResponse(page(root, target.name, diff.body, rel, views, panel), status_code=diff.status)
        if is_markdown and view == "pdf":
            filename = quote(target.with_suffix(".pdf").name)
            headers = {"Content-Disposition": f"inline; filename*=UTF-8''{filename}"}
            try:
                pdf = render_pdf(target, rel)
            except OSError:
                body = f'<div class="markdown-body"><p>{html.escape(PDF_SETUP_HINT)}</p></div>'
                views = view_links(rel, "pdf", markdown=True)
                return HTMLResponse(page(root, target.name, body, rel, views), status_code=500)
            return Response(pdf, media_type="application/pdf", headers=headers)
        if is_markdown and view == "edit":
            views = view_links(rel, "edit", markdown=True)
            return HTMLResponse(page(root, target.name, edit_body(target, rel), rel, views))
        if is_markdown and view != "source":
            notes_attrs = (
                f' data-notes-path="{html.escape(rel.as_posix())}" data-notes-version="{version(target.read_bytes())}"'
            )
            body = f'<div class="markdown-body"{notes_attrs}>{render_markdown(target, notes=True)}</div>'
            views = view_links(rel, "rendered", markdown=True)
            return HTMLResponse(page(root, target.name, body, rel, views))
        views = view_links(rel, "source", markdown=is_markdown)
        return HTMLResponse(page(root, target.name, render_source(target), rel, views))

    return app
