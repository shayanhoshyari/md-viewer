from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from md_viewer.app import create_app
from md_viewer.diff import BadDiffParam, DiffRequest
from md_viewer.diff_blocks import block_rows, cut_blocks, mark_words, render_blocks
from md_viewer.diff_text import intraline, unified_table
from md_viewer.github import github_url, parse_remote
from md_viewer.layout import resolve_safe, tree_html
from md_viewer.markdown import MD, github_slug, parse_markdown, section_numbers_enabled
from md_viewer.scm import Change, Scope, file_tree, parse_name_status, tree_items


@pytest.mark.parametrize(
    ("text", "slug"),
    [
        ("Hello World", "hello-world"),
        ("1. Setup & run!", "1-setup-run"),
        ("  Trailing  space ", "trailing-space"),
        ("Ünïcode ok", "ünïcode-ok"),
    ],
)
def test_github_slug(text: str, slug: str) -> None:
    assert github_slug(text) == slug


@pytest.mark.parametrize(
    ("source", "math"),
    [
        ("costs $5 and $200k", False),
        ("SQL uses $1 here", False),
        ("a $ b $ c", False),
        ("inline $x^2$ math", True),
        ("$$\nx\n$$", True),
    ],
)
def test_math_dollar_rules(source: str, math: bool) -> None:
    assert ('class="math' in MD.render(source)) is math


@pytest.mark.parametrize(
    ("source", "enabled"),
    [
        ("# T\n\n## A\n", True),
        ("<!-- section-numbers: false -->\n# T\n", False),
        ("```\n<!-- section-numbers: false -->\n```\n", True),
        ("~~~~\n<!-- section-numbers: false -->\n~~~~\n<!-- section-numbers: false -->\n", False),
        ("\n" * 20 + "<!-- section-numbers: false -->\n", True),
    ],
)
def test_section_numbers_enabled(source: str, enabled: bool) -> None:
    assert section_numbers_enabled(source) is enabled


TABLE = "| Task | Due Date |\n| - | - |\n| a | 2 |\n"


@pytest.mark.parametrize(
    ("comment", "marked"),
    [
        ("<!-- default-sort: Due Date desc -->\n", '<th data-default-sort="desc">Due Date</th>'),
        ("<!-- default-sort: due date -->\n\n", '<th data-default-sort="asc">Due Date</th>'),
        ("<!-- default-sort: Nope -->\n", None),
        ("<!-- default-sort: Task sideways -->\n", None),
        ("<!-- default-sort: Task -->\n\ntext\n\n", None),
    ],
)
def test_default_sort(comment: str, marked: str | None) -> None:
    html = MD.render(comment + TABLE)
    if marked is None:
        assert "data-default-sort" not in html
    else:
        assert marked in html


def test_resolve_safe(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "a").mkdir()
    assert resolve_safe(root, "") == root
    assert resolve_safe(root, "a/../a/b.md") == root / "a" / "b.md"
    for escape in ("..", "../x.md", "a/../../x.md"):
        with pytest.raises(HTTPException):
            resolve_safe(root, escape)


def tree_links(root: Path) -> list[str]:
    return re.findall(r'<a href="/([^"]+)"', tree_html(root))


def test_tree_lists_every_file_but_the_tree_ignores(tmp_path: Path) -> None:
    for rel in [".hidden/c.md", ".gitignore", "e.png", "Makefile", "tmp/t.log", "archive/a.md", "sub/archive/b.md"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n")
    (tmp_path / "empty").mkdir()
    (tmp_path / "md-viewer.toml").write_text('[tree]\nignore = ["tmp", "sub/archive"]\n[check]\nignore = ["archive"]\n')
    assert tree_links(tmp_path) == [
        ".hidden/c.md",
        "archive/a.md",
        ".gitignore",
        "e.png",
        "Makefile",
        "md-viewer.toml",
    ]


def test_tree_with_no_config_hides_the_default_junk(tmp_path: Path) -> None:
    for rel in [".git/HEAD", ".venv/x.py", "__pycache__/a.pyc", ".DS_Store", "a.md"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n")
    assert tree_links(tmp_path) == ["a.md"]


def test_intraline_marks_changed_words() -> None:
    assert intraline("the quick fox", "the slow fox") == ("the <mark>quick</mark> fox", "the <mark>slow</mark> fox")


def test_intraline_dissimilar_lines_are_only_escaped() -> None:
    assert intraline("<a>", "totally different") == ("&lt;a&gt;", "totally different")


def test_pdf_view_returns_pdf_or_setup_hint(repo: Path) -> None:
    response = TestClient(create_app(repo)).get("/clean.md?view=pdf")
    if response.status_code == 200:
        assert response.headers["content-type"] == "application/pdf"
        assert response.content.startswith(b"%PDF")
    else:
        assert response.status_code == 500
        assert "brew install pango" in response.text


def test_fastapi_builtin_routes_do_not_shadow_files(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "README.md").write_text("# Docs\n")
    (tmp_path / "openapi.json").write_text('{"mine": true}\n')
    client = TestClient(create_app(tmp_path), follow_redirects=False)
    assert client.get("/docs").headers["location"] == "/docs/README.md"
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json?view=raw").text == '{"mine": true}\n'


def test_api_docs_list_only_the_api(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path))
    assert "swagger" in client.get("/_docs").text.lower()
    schema = client.get("/_openapi.json").json()
    assert sorted(schema["paths"]) == [
        "/_file",
        "/_kill",
        "/_notes",
        "/_restart",
        "/_servers",
        "/_settings",
        "/_whoami",
    ]
    notes = schema["paths"]["/_notes"]
    assert sorted(notes) == ["delete", "put"]
    assert "text" in notes["put"]["requestBody"]["content"]["application/json"]["schema"]["properties"]


@pytest.mark.parametrize("base", ["--output=x", "HEAD~1", "abc", "a" * 41, "ABCDEF0"])
def test_diff_request_rejects_bad_base(base: str) -> None:
    with pytest.raises(BadDiffParam):
        DiffRequest.from_query({"base": base}, markdown=True)


def test_diff_request_defaults_and_links() -> None:
    request = DiffRequest.from_query({"to": "abcdef0", "mode": "rendered"}, markdown=False)
    assert request == DiffRequest()  # `to` needs a SHA base; mode is ignored for non-markdown
    sha = DiffRequest.from_query({"base": "abcdef0", "to": "1234567"}, markdown=True)
    assert sha.query(layout="split") == "?view=diff&base=abcdef0&to=1234567&layout=split"
    assert sha.query(base="auto") == "?view=diff"


def keys(text: str) -> list[str]:
    tokens, _, source = parse_markdown(text)
    return [key or "" for key, _ in cut_blocks(source, tokens)]


def test_cut_blocks_lists_and_fences() -> None:
    text = "- a\n- b\n\n3. x\n4. y\n\n```\none\n\ntwo\n```\n"
    assert keys(text) == ["- a", "- b", "3. x", "4. y", "```\none\n\ntwo\n```"]
    blocks = render_blocks(text, old=False)
    assert blocks[2].html.startswith('<ol start="3">') and blocks[3].html.startswith('<ol start="4">')


def test_inserted_section_is_only_additions() -> None:
    old = "# T\n\n## A\n\nx\n\n## B\n\ny\n"
    new = "# T\n\n## A\n\nx\n\n## New\n\nz\n\n## B\n\ny\n"
    rows = block_rows(render_blocks(old, old=True), render_blocks(new, old=False))
    assert [kind for kind, _, _ in rows] == ["same", "same", "same", "add", "add", "same", "same"]
    assert "3. B" in str(rows[-2][2] and rows[-2][2].html)  # renumbered, still unchanged


def test_changed_run_pairs_by_type() -> None:
    old = "Gone paragraph.\n\n| a |\n| - |\n| 1 |\n"
    new = "| a |\n| - |\n| 2 |\n"
    rows = block_rows(render_blocks(old, old=True), render_blocks(new, old=False))
    assert [kind for kind, _, _ in rows] == ["del", "change"]


@pytest.mark.parametrize(
    ("old", "new", "kinds"),
    [
        ("a\nb\n", "a\nx\nb\n", ["same", "add", "same"]),
        ("a\nx\nb\n", "a\nb\n", ["same", "del", "same"]),
        ("a\nold line\nb\n", "a\nnew line\nb\n", ["same", "del", "add", "same"]),
    ],
)
def test_unified_rows(old: str, new: str, kinds: list[str]) -> None:
    assert re.findall(r'<td class="(same|del|add)">', unified_table(old, new)) == kinds


def test_mark_words_in_rendered_blocks() -> None:
    old, new = mark_words(
        "<p>Use <code>layout=unified</code>, and more &lt;text&gt;.</p>",
        "<p>Use <code>layout=split</code> for side by side, and more &lt;text&gt;.</p>",
    )
    assert old == "<p>Use <code>layout=<mark>unified</mark></code>, and more &lt;text&gt;.</p>"
    assert (
        new == "<p>Use <code>layout=<mark>split</mark></code> <mark>for side by side</mark>, and more &lt;text&gt;.</p>"
    )


def test_mark_words_skips_dissimilar_and_scripted_blocks() -> None:
    assert mark_words("<p>One two three</p>", "<p>Four five six</p>") == (
        "<p>One two three</p>",
        "<p>Four five six</p>",
    )
    mermaid = ('<div class="mermaid">graph A--&gt;B</div>', '<div class="mermaid">graph A--&gt;C</div>')
    assert mark_words(*mermaid) == mermaid


def test_scope_maps_repo_paths_to_root(tmp_path: Path) -> None:
    below = Scope(tmp_path, tmp_path / "site")
    assert below.pathspec == "site"
    assert below.relative("site/a/b.md") == "a/b.md"
    assert below.relative("other/c.md") is None
    above = Scope(tmp_path / "repo", tmp_path)
    assert above.pathspec == "."
    assert above.relative("x.md") == "repo/x.md"


def test_parse_name_status_renames_and_root() -> None:
    scope = Scope(Path("/r"), Path("/r/site"))
    out = "M\0site/a.md\0R095\0site/old.md\0site/new.md\0D\0elsewhere.md\0A\0site/sub/c.md\0"
    assert parse_name_status(out, scope) == [Change("M", "a.md"), Change("R", "new.md"), Change("A", "sub/c.md")]


def test_commit_param_rules() -> None:
    assert DiffRequest.from_query({"commit": "abcdef0"}, markdown=True).query() == "?view=diff&commit=abcdef0"
    with pytest.raises(BadDiffParam):
        DiffRequest.from_query({"commit": "abcdef0", "base": "staged"}, markdown=True)
    with pytest.raises(BadDiffParam):
        DiffRequest.from_query({"commit": "HEAD"}, markdown=True)


def test_changed_files_tree_compacts_single_folder_chains() -> None:
    changes = [Change("M", "src/pkg/a.py"), Change("A", "src/pkg/static/b.css"), Change("M", "README.md")]
    out = tree_items(file_tree(changes), "README.md", DiffRequest())
    summaries = re.findall(r"<summary>([^<]*)</summary>", out)
    assert summaries == ["src/pkg", "static"]
    assert out.index("src/pkg") < out.index("README.md")  # folders before files


def test_a_bad_config_answers_500_with_its_message(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("# A\n")
    (tmp_path / "md-viewer.toml").write_text('[tree]\nignore = "a"\n')
    response = TestClient(create_app(tmp_path)).get("/a.md")
    assert response.status_code == 500
    assert response.text == f"{tmp_path / 'md-viewer.toml'}: [tree] ignore is not a list of strings"


def test_text_opens_as_source_and_binary_is_served_as_is(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("*.log\n")
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    (tmp_path / "logo.svg").write_text("<svg/>\n")
    (tmp_path / "blob").write_bytes(b"\x89PNG\x00\x01")
    client = TestClient(create_app(tmp_path))
    for text in ("/.gitignore", "/Dockerfile"):
        assert client.get(text).headers["content-type"].startswith("text/html")
    assert client.get("/logo.svg").headers["content-type"] == "image/svg+xml"  # in the default binary list
    blob = client.get("/blob")
    assert blob.headers["content-type"] == "application/octet-stream" and blob.content == b"\x89PNG\x00\x01"
    assert client.get("/blob?view=raw").content == b"\x89PNG\x00\x01"


def test_the_config_binary_list_matches_names_and_any_case_suffixes(tmp_path: Path) -> None:
    (tmp_path / "md-viewer.toml").write_text('[files]\nbinary = [".csv", "LICENSE"]\n')
    for name in ("a.CSV", "LICENSE", "logo.svg"):
        (tmp_path / name).write_text("x\n")
    client = TestClient(create_app(tmp_path))
    assert client.get("/a.CSV").headers["content-type"].startswith("text/csv")
    assert client.get("/LICENSE").headers["content-type"] == "application/octet-stream"
    assert client.get("/logo.svg").headers["content-type"].startswith("text/html")  # the toml replaces the default


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ('[files]\nbinary = ".png"\n', "[files] binary is not a list of strings"),
        ('[files]\nbinary = ["a/b"]\n', "[files] binary has a bad entry 'a/b'"),
        ('[files]\nbinary = ["."]\n', "[files] binary has a bad entry '.'"),
        ("[files]\ntext = []\n", "[files] holds only `binary`"),
    ],
)
def test_a_bad_files_table_is_an_error(tmp_path: Path, toml: str, message: str) -> None:
    (tmp_path / "md-viewer.toml").write_text(toml)
    (tmp_path / "a.md").write_text("# A\n")
    assert TestClient(create_app(tmp_path)).get("/a.md").text == f"{tmp_path / 'md-viewer.toml'}: {message}"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/someone/notes.git", ("someone", "notes")),
        ("https://github.com/someone/notes", ("someone", "notes")),
        ("https://token@github.com/someone/notes.git\n", ("someone", "notes")),
        ("git@github.com:someone/my.notes.git", ("someone", "my.notes")),
        ("ssh://git@github.com/someone/notes.git", ("someone", "notes")),
        ("https://gitlab.com/someone/notes.git", None),
        ("https://example.com/github.com/someone/notes", None),
        ("/srv/git/notes.git", None),
    ],
)
def test_parse_remote(url: str, expected: tuple[str, str] | None) -> None:
    assert parse_remote(url) == expected


def run_git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True, capture_output=True)


def test_github_url_follows_origin_branch_and_the_path_from_the_repo_top(tmp_path: Path) -> None:
    top = tmp_path.resolve() / "repo"
    (top / "docs" / "sub").mkdir(parents=True)
    file = top / "docs" / "sub" / "a file.md"
    file.write_text("# A\n")
    assert github_url(top / "docs", Path("sub/a file.md")) is None  # not a repository
    run_git(top, "init", "-q")
    assert github_url(top / "docs", Path("sub/a file.md")) is None  # no origin
    run_git(top, "remote", "add", "origin", "git@github.com:someone/notes.git")
    run_git(top, "checkout", "-q", "-b", "feature/x")
    link = "https://github.com/someone/notes/blob/feature/x/docs/sub/a%20file.md"
    assert github_url(top / "docs", Path("sub/a file.md")) == link
    # The tree marks only the open file's row, with both buttons.
    tree = tree_html(top / "docs", Path("sub/a file.md"))
    assert tree.count("<button") == 2
    assert f'data-copy="{file}"' in tree
    assert f'data-copy="{link}"' in tree
    assert "<button" not in tree_html(top / "docs", Path("sub"))
    run_git(top, "remote", "set-url", "origin", "https://gitlab.com/someone/notes.git")
    assert tree_html(top / "docs", Path("sub/a file.md")).count("<button") == 1
