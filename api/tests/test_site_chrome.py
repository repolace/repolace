"""One header and one footer on every public page.

The site template renders its own; the benchmark, retrieval and demo pages and the documentation shell each carry a
hand copy, and the benchmark stylesheet carries a copy of the CSS. These tests are what keeps the copies equal.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "api" / "repolace_api" / "site"
REPORTS = ["benchmark_site", "retrieval_site", "demo_site"]


def _docs_shell() -> str:
    """SHELL as written, read as text: importing build_site.py is not needed to read one string."""
    source = (ROOT / "docs" / "tools" / "build_site.py").read_text()
    return re.search(r'^SHELL = """(.*?)^"""', source, re.DOTALL | re.MULTILINE).group(1).replace("{base}", "/documentation")


def _template() -> str:
    # Drop the Jinja tags; the header and footer hold nothing else that depends on rendering.
    return re.sub(r"\{%.*?%\}|\{\{.*?\}\}", "", (SITE / "templates" / "base.html").read_text())


COPIES = {
    "site template": _template(),
    "docs shell": _docs_shell(),
    **{name: (SITE / name / "index.html").read_text() for name in REPORTS},
    **{p.relative_to(SITE).as_posix(): p.read_text() for p in sorted((SITE / "docs_site").rglob("index.html"))},
}


class Outline(HTMLParser):
    """Every element (tag and attributes, except which link is current) and every run of text, in order."""

    def __init__(self, fragment: str):
        super().__init__()
        self.items: list[tuple] = []
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._label = ""
        self.feed(fragment)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.items.append((tag, tuple(sorted((k, v) for k, v in attrs if k != "aria-current"))))
        if tag == "a":
            self._href, self._label = dict(attrs)["href"], ""

    def handle_endtag(self, tag):
        self.items.append(("/" + tag,))
        if tag == "a":
            self.links.append((self._href, " ".join(self._label.split())))
            self._href = None

    def handle_data(self, data):
        if self._href is not None:
            self._label += data
        if text := " ".join(data.split()):
            self.items.append(("text", text))


def part(page: str, opening: str, closing: str) -> Outline:
    assert page.count(opening) == 1, opening
    start = page.index(opening)
    return Outline(page[start : page.index(closing, start) + len(closing)])


def header(page: str) -> Outline:
    return part(page, '<header class="topbar">', "</header>")


def footer(page: str) -> Outline:
    return part(page, '<footer class="foot">', "</footer>")


@pytest.mark.parametrize("name", list(COPIES))
def test_the_header_is_the_same_everywhere(name):
    expected, found = header(COPIES["site template"]), header(COPIES[name])
    assert found.links == expected.links
    assert found.items == expected.items


@pytest.mark.parametrize("name", list(COPIES))
def test_the_footer_is_the_same_everywhere(name):
    expected, found = footer(COPIES["site template"]), footer(COPIES[name])
    assert found.links == expected.links
    assert found.items == expected.items


def test_the_header_and_footer_link_where_they_should():
    top = header(COPIES["site template"]).links
    assert top == [
        ("/", "repolace"),
        ("/", "Overview"), ("/benchmark/", "Benchmark"), ("/documentation/", "Docs"),
        ("/", "Overview"), ("/benchmark/", "Benchmark"), ("/documentation/", "Docs"),
        ("/demo/", "Demo"), ("/pricing", "Pricing"), ("/waitlist", "Join the waitlist"),
        ("/sign-in", "Sign in with GitHub"),
    ]
    bottom = footer(COPIES["site template"]).links
    assert [href for href, _ in bottom] == ["/", "/benchmark/", "/documentation/", "/demo/", "/pricing", "/waitlist", "/source", "/privacy", "/terms"]
    # The retrieval page may load nothing over https, so the one shared footer has internal links only.
    assert all(href.startswith("/") and not href.startswith("//") for href, _ in top + bottom)


@pytest.mark.parametrize("name", REPORTS)
def test_a_reports_section_links_are_a_second_bar_and_point_at_real_sections(name):
    page = COPIES[name]
    if name == "benchmark_site":
        # The benchmark page opens with a summary; its section links head the report below it, inside <main>. The
        # header must still not stick there, or it would cover the bar that does.
        assert page.index("<main") < page.index('class="wrap bm-summary"') < page.index('<nav class="subnav"') < page.index('id="headline"')
        assert "body:has(main > .subnav) > .topbar { position: relative; }" in (SITE / name / "style.css").read_text()
    else:
        # Directly after the header: the stylesheet finds a report's header by that (`.topbar:has(+ .subnav)`).
        assert re.search(r'</header>\s*<nav class="subnav" aria-label="Sections">', page)
    links = part(page, '<nav class="subnav"', "</nav>").links
    assert links
    for href, label in links:
        assert href.startswith("#") and f'id="{href[1:]}"' in page, (href, label)


def test_every_page_with_the_theme_button_loads_a_script_that_drives_it():
    """The phone menu is a <details> and needs no script; the theme button does."""
    for name in REPORTS:
        assert "initTheme();" in (SITE / name / "js" / "main.js").read_text(), name
        assert "initNavSpy();" in (SITE / name / "js" / "main.js").read_text(), name
    assert "querySelectorAll('.subnav a[href^=\"#\"]')" in (SITE / "benchmark_site" / "js" / "core.js").read_text()
    assert 'getElementById("theme")' in (SITE / "docs_site" / "docs.js").read_text()
    assert '<script src="/documentation/docs.js" defer></script>' in COPIES["docs shell"]


def _chrome(path: Path) -> str:
    css = path.read_text()
    assert css.count("/* chrome:start */") == 1 and css.count("/* chrome:end */") == 1, path
    block = css[css.index("/* chrome:start */") : css.index("/* chrome:end */")]
    assert ".topbar" in block and ".foot" in block
    return block


def test_the_header_and_footer_css_is_copied_byte_for_byte():
    assert _chrome(SITE / "benchmark_site" / "style.css") == _chrome(SITE / "static" / "site.css")


@pytest.mark.parametrize("name", ["retrieval_site/style.css", "demo_site/style.css", "docs_site/docs.css"])
def test_the_other_stylesheets_import_the_copy_and_do_not_restyle_it(name):
    css = (SITE / name).read_text()
    assert '@import url("/benchmark/style.css");' in css
    assert not re.search(r"\.(?:topbar|topnav|menu-list|iconbtn|signin|foot|footrow)\b", css)
