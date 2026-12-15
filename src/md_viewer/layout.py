"""The page shell, the sidebar tree, view tabs, directory listings and path safety."""

from __future__ import annotations

import html
from importlib.resources import files
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException

from md_viewer.config import find_config, listing, walk
from md_viewer.github import github_url
from md_viewer.highlight import SHIKI_DARK_THEME, SHIKI_THEME, SHIKI_VERSION
from md_viewer.settings import Theme, read_theme


def static_text(name: str) -> str:
    """A file from the package's static/ folder."""
    return files("md_viewer").joinpath("static", name).read_text(encoding="utf-8")


STYLE = static_text("style.css")
CLIENT_JS = static_text("client.js")
KATEX_VERSION = "0.16.22"


def resolve_safe(root: Path, request_path: str) -> Path:
    target = (root / request_path).resolve()
    if target != root and root not in target.parents:
        raise HTTPException(status_code=404)
    return target


# GitHub's mark, drawn in the text color.
GITHUB_MARK = (
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 0c4.42 0 8 3.58 8 8a8.013 8.013 0 0 1-5.45 7.59c-.4.08'
    "-.55-.17-.55-.38 0-.27.01-1.13.01-2.2 0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 0-.88-.31-1.59-.82-2.15"
    ".08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82-.64-.18-1.32-.27-2-.27-.68 0-1.36.09-2 .27-1.53-1.03-2.2-.82-2.2-.82"
    "-.44 1.1-.16 1.92-.08 2.12-.51.56-.82 1.28-.82 2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 1.07-.46.21-1.61"
    ".55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38.01.53.34.19.73.9.82 1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01"
    ' 1.49 0 .21-.15.45-.55.38A7.995 7.995 0 0 1 0 8c0-4.42 3.58-8 8-8Z"/></svg>'
)

# Folder names end in `/` and hold their entries; a file maps to an empty dict.
type Tree = dict[str, Tree]


def copy_button(text: str, title: str, label: str) -> str:
    """A button that copies `text` to the clipboard (client.js)."""
    return f'<button class="tree-copy" data-copy="{html.escape(text)}" title="{title}">{label}</button>'


def tree_html(root: Path, current: Path | None = None) -> str:
    """The sidebar tree: every file the `[tree]` list leaves, folders first, then files, case-insensitive.
    The row of the file `current` (root-relative) is marked, with buttons copying its path and its GitHub link."""
    here = current.as_posix() if current else None
    nested: Tree = {}
    for path in walk(root, find_config(root).tree):
        node = nested
        for part in path.relative_to(root).parts[:-1]:
            node = node.setdefault(part + "/", {})
        node[path.name] = {}

    def render(node: Tree, prefix: str) -> list[str]:
        lines: list[str] = []
        for key in sorted(node, key=lambda k: (not k.endswith("/"), k.lower())):
            if key.endswith("/"):
                lines.append(f'<li class="dir"><details><summary>{html.escape(key)}</summary><ul>')
                lines.extend(render(node[key], prefix + key))
                lines.append("</ul></details></li>")
            else:
                href = "/" + quote(prefix + key)
                if prefix + key != here:
                    lines.append(f'<li><a href="{href}">{html.escape(key)}</a></li>')
                    continue
                rel = Path(prefix + key)
                buttons = copy_button(str(root / rel), "Copy full path", "&#10697;")
                link = github_url(root, rel)
                if link is not None:
                    buttons += copy_button(link, "Copy GitHub link", GITHUB_MARK)
                link_html = f'<a href="{href}" class="current">{html.escape(key)}</a>'
                lines.append(f'<li class="current">{buttons}{link_html}</li>')
        return lines

    return '<ul class="tree-root">' + "\n".join(render(nested, "")) + "</ul>"


def view_links(rel: Path, current: str, *, markdown: bool, text: bool = True) -> str:
    """Tab bar of the file's views; Source is the default view for non-Markdown, and a binary file only has Diff."""
    href = "/" + quote(rel.as_posix())
    diff = ("diff", "Diff", href + "?view=diff")
    source_tab = ("source", "Source", href + "?view=source" if markdown else href)
    raw_tab = ("raw", "Raw", href + "?view=raw")
    if not text:
        options = [diff]
    elif markdown:
        edit = ("edit", "Edit", href + "?view=edit")
        options = [("rendered", "Rendered", href), edit, diff, source_tab, raw_tab, ("pdf", "PDF", href + "?view=pdf")]
    else:
        options = [source_tab, diff, raw_tab]
    links = [
        f'<a href="{url}"' + (' class="active"' if name == current else "") + f">{label}</a>"
        for name, label, url in options
    ]
    return '<div class="views">' + "".join(links) + "</div>"


def short_path(path: Path) -> str:
    """The path with the home folder written as `~`."""
    home = Path.home()
    if path == home or home in path.parents:
        return "~/" + path.relative_to(home).as_posix() if path != home else "~"
    return str(path)


def servers_html(root: Path) -> str:
    """The sidebar header: this server's root, opening a list of every running md-viewer (filled by client.js),
    and a button copying the root path."""
    name = html.escape(root.name or str(root))
    return (
        '<div class="servers-head">'
        f'<details class="servers"><summary title="{html.escape(short_path(root))}">{name}</summary>'
        '<ul class="server-list"><li class="server-note">Looking…</li></ul></details>'
        f'<button class="copy-root" data-copy="{html.escape(str(root))}" title="Copy folder path">&#10697;</button>'
        "</div>"
    )


# The theme button's label and title for each choice; a click moves to the next one.
THEME_BUTTON = {
    "auto": ("&#9680;", "Theme: follows the system. Click for dark"),
    "dark": ("&#9790;", "Theme: dark. Click for light"),
    "light": ("&#9728;", "Theme: light. Click to follow the system"),
}


def theme_button(choice: Theme) -> str:
    label, title = THEME_BUTTON[choice]
    return f'<button class="theme-toggle" title="{title}">{label}</button>'


def page(root: Path, title: str, body: str, rel: Path, views: str = "", panel: str = "") -> str:
    body_class = ' class="has-scm"' if panel else ""
    scm_html = ""
    scm_script = ""
    if panel:
        scm_html = '\n  <button class="scm-toggle" title="Toggle source control">&#8644;</button>\n  ' + panel
        scm_script = (
            '\n    try { if (localStorage.getItem("scmHidden")) '
            'document.documentElement.classList.add("scm-hidden"); } catch (e) {}'
        )
    choice = read_theme()
    return f"""<!doctype html>
<html data-theme-choice="{choice}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <link rel="preconnect" href="https://esm.sh" crossorigin>
  <link rel="stylesheet" href="/_static/pygments.css">
  <link rel="stylesheet" href="/_static/style.css">
  <script>
    (function () {{
      var root = document.documentElement, choice = root.dataset.themeChoice;
      var dark = choice === "dark" || (choice !== "light" && matchMedia("(prefers-color-scheme: dark)").matches);
      root.dataset.theme = dark ? "dark" : "light";
    }})();
    try {{ if (localStorage.getItem("navHidden")) document.documentElement.classList.add("nav-hidden"); }} catch (e) {{}}{scm_script}
    window.__shikiVersion = "{SHIKI_VERSION}";
    window.__shikiTheme = "{SHIKI_THEME}";
    window.__shikiDarkTheme = "{SHIKI_DARK_THEME}";
  </script>
  <script type="module">
    import mermaid from "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";
    const nodes = [...document.querySelectorAll(".mermaid")];
    for (const el of nodes) el.dataset.source = el.textContent;
    // Draws every diagram from its source; client.js calls it again when the theme changes.
    window.__renderMermaid = (dark) => {{
      mermaid.initialize({{ startOnLoad: false, theme: dark ? "dark" : "default" }});
      for (const el of nodes) {{
        el.removeAttribute("data-processed");
        el.textContent = el.dataset.source;
      }}
      return nodes.length ? mermaid.run({{ nodes }}) : Promise.resolve();
    }};
    window.__renderMermaid(document.documentElement.dataset.theme === "dark");
  </script>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@{KATEX_VERSION}/dist/katex.min.css">
  <script type="module">
    import katex from "https://cdn.jsdelivr.net/npm/katex@{KATEX_VERSION}/dist/katex.mjs";
    for (const el of document.querySelectorAll(".markdown-body .math")) {{
      katex.render(el.textContent, el, {{ displayMode: el.classList.contains("block"), throwOnError: false }});
    }}
  </script>
</head>
<body{body_class}>
  <aside class="sidebar">
    {servers_html(root)}
    <input class="tree-filter" type="search" placeholder="Filter files ( / )" autocomplete="off" spellcheck="false">
    {tree_html(root, rel)}
  </aside>
  <main class="content">
    <button class="nav-toggle" title="Toggle sidebar">&#9776;</button>
    {theme_button(choice)}
    <div class="path">{html.escape(rel.as_posix())}{views}</div>
    {body}
  </main>{scm_html}
  <script type="module" src="/_static/client.js"></script>
</body>
</html>"""  # noqa: E501


def directory_listing(root: Path, path: Path, rel: Path) -> str:
    rows = []
    if rel.parts:
        rows.append('<li><a href="../">../</a></li>')
    for child in listing(path, find_config(root).tree):
        suffix = "/" if child.is_dir() else ""
        name = child.name + suffix
        rows.append(f'<li><a href="{quote(name)}">{html.escape(name)}</a></li>')
    return "<h1>Directory</h1><ul>" + "\n".join(rows) + "</ul>"
