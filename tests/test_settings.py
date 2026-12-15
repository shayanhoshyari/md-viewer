"""The theme setting: `POST /_settings`, `settings.json`, and the page's theme choice."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from md_viewer.app import create_app
from md_viewer.settings import read_theme

ORIGIN = "http://127.0.0.1:8123"


@pytest.fixture
def site(tmp_path: Path) -> Path:
    root = tmp_path / "site"
    root.mkdir()
    (root / "doc.md").write_text("# Doc\n")
    return root


def client(root: Path) -> TestClient:
    return TestClient(create_app(root), base_url=ORIGIN)


def post(root: Path, body: object, **headers: str):  # noqa: ANN201
    return client(root).post("/_settings", json=body, headers={"Origin": ORIGIN, **headers})


def test_saved_theme_reaches_every_server(site: Path, tmp_path: Path, state_folder: Path) -> None:
    assert '<html data-theme-choice="auto">' in client(site).get("/doc.md").text
    r = post(site, {"theme": "dark"})
    assert r.status_code == 200, r.text
    assert json.loads((state_folder / "settings.json").read_text()) == {"theme": "dark"}
    other = tmp_path / "other"
    other.mkdir()
    page = client(other).get("/").text
    assert '<html data-theme-choice="dark">' in page
    assert 'class="theme-toggle" title="Theme: dark. Click for light"' in page


def test_other_settings_are_kept(site: Path, state_folder: Path) -> None:
    state_folder.mkdir()
    (state_folder / "settings.json").write_text('{"theme": "dark", "later": 1}')
    assert post(site, {"theme": "light"}).status_code == 200
    assert json.loads((state_folder / "settings.json").read_text()) == {"theme": "light", "later": 1}


@pytest.mark.parametrize("text", ["", "{broken", "[]", '{"theme": "sepia"}'])
def test_bad_file_reads_as_auto(state_folder: Path, text: str) -> None:
    state_folder.mkdir()
    (state_folder / "settings.json").write_text(text)
    assert read_theme() == "auto"


def test_refusals(site: Path, state_folder: Path) -> None:
    assert post(site, {"theme": "sepia"}).status_code == 400
    assert post(site, {}).status_code == 400
    assert post(site, {"theme": "dark"}, Origin="http://evil.example").status_code == 403
    assert client(site).post("/_settings", json={"theme": "dark"}).status_code == 403  # no Origin
    form = client(site).post("/_settings", content="{}", headers={"Origin": ORIGIN, "Content-Type": "text/plain"})
    assert form.status_code == 415
    assert not (state_folder / "settings.json").exists()


def test_pygments_css_has_both_themes(site: Path) -> None:
    css = client(site).get("/_static/pygments.css").text
    assert ".code-block .k {" in css
    assert 'html[data-theme="dark"] .code-block .k {' in css
    # The dark block's background comes from style.css, as the light one's does.
    assert 'html[data-theme="dark"] .code-block {' not in css
