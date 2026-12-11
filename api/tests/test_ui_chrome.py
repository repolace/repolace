"""The app's header and footer are the website's: the same CSS, with links that cross between the two."""

import re
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from repolace_api.config import UiSettings
from repolace_api.ui import STATIC_DIR, mount_ui
from repolace_api.ui.router import SOURCE_URL, env, error_page

SITE_DIR = Path(__file__).resolve().parents[1] / "repolace_api" / "site"
DEFAULT_SITE = "https://repolace.rounakkumarsingh.com"
PAGE_SECTIONS = {"repos": "repos", "tasks": "repos", "task": "repos", "new_task": "repos", "account": "account"}


def chrome(css: str) -> str:
    assert css.count("/* chrome:start */") == 1 and css.count("/* chrome:end */") == 1
    return css[css.index("/* chrome:start */") : css.index("/* chrome:end */")]


@pytest.fixture(autouse=True)
def default_site_url(monkeypatch):
    """The template environment is module-wide: start from the default and put back what was there."""
    monkeypatch.delenv("UI_SITE_URL", raising=False)
    monkeypatch.setitem(env.globals, "site_url", DEFAULT_SITE)


def links(html: str, opening: str) -> list[tuple[str, str]]:
    """(href, text) of every link in the element that `opening` starts."""
    start = html.index(opening) + len(opening)
    body = re.split(r"</(?:nav|div)>", html[start:], maxsplit=1)[0]
    return re.findall(r'<a href="([^"]*)"[^>]*>([^<]*)</a>', body)


def current(html: str) -> list[str]:
    header = html[html.index('<header class="topbar">') : html.index("</header>")]
    return re.findall(r'aria-current="page">([^<]*)</a>', header)


def page(section: str) -> str:
    source = '{% extends "base.html" %}{% block section %}' + section + "{% endblock %}"
    return env.from_string(source).render()


def test_the_header_and_footer_css_is_a_copy_of_the_websites():
    assert chrome((STATIC_DIR / "app.css").read_text()) == chrome((SITE_DIR / "static" / "site.css").read_text())


def test_the_header_links_to_the_apps_pages_and_the_websites():
    html = error_page(404, "Not found.").body.decode()
    primary = [
        ("/ui/repos", "Repositories"),
        (f"{DEFAULT_SITE}/benchmark/", "Benchmark"),
        (f"{DEFAULT_SITE}/documentation/", "Docs"),
    ]
    assert links(html, '<nav class="topnav" aria-label="Primary">') == primary
    # Account is a plain link of its own at the right end of the header.
    assert '<a href="/ui/account" class="account">Account</a>' in html
    # On a phone the menu replaces all of those, so it must carry all of them.
    menu = links(html, '<div class="menu-list">')
    assert menu == [*primary, ("/ui/account", "Account"), (f"{DEFAULT_SITE}/demo/", "Demo"), (f"{DEFAULT_SITE}/pricing", "Pricing")]
    assert '<a class="mark" href="/ui/repos" aria-label="repolace home">repolace</a>' in html
    assert '<button type="button" id="theme-toggle" class="btn themebtn" hidden>Theme: system</button>' in html
    assert "<img" not in html


def test_the_footer_has_the_same_links_as_the_websites():
    html = error_page(404, "Not found.").body.decode()
    website = (SITE_DIR / "templates" / "base.html").read_text()
    # The website writes its own pages as paths; from the app they need its address. Its `/source` is a redirect
    # to GitHub (its report pages carry no external URL); the app links there directly.
    expected = [
        (SOURCE_URL if href == "/source" else f"{DEFAULT_SITE}{href}", text)
        for href, text in links(website, '<nav aria-label="Footer">')
    ]
    assert len(expected) == 9
    assert links(html, '<nav aria-label="Footer">') == expected


@pytest.mark.parametrize(
    ("section", "expected"),
    # Twice each: once in the header, once in the phone menu.
    [("repos", ["Repositories"] * 2), ("account", ["Account"] * 2), ("", [])],
)
def test_only_the_section_being_viewed_is_marked_current(section, expected):
    html = page(section)
    assert current(html) == expected
    assert 'aria-current="true"' not in html


@pytest.mark.parametrize(("template", "section"), PAGE_SECTIONS.items())
def test_each_page_template_names_its_section(template, section):
    text = (Path(env.loader.searchpath[0]) / f"{template}.html").read_text()
    assert f"{{% block section %}}{section}{{% endblock %}}" in text


def test_breadcrumbs_and_the_page_action_sit_below_the_header():
    source = '{% extends "base.html" %}{% block crumbs %}<li>here</li>{% endblock %}{% block action %}<a>act</a>{% endblock %}'
    html = env.from_string(source).render()
    order = [html.index(s) for s in ("</header>", 'class="subbar wrap"', "<li>here</li>", "<a>act</a>", "<main ")]
    assert order == sorted(order)


@pytest.mark.anyio
async def test_mounting_takes_the_website_address_from_the_setting(monkeypatch):
    monkeypatch.setenv("UI_SITE_URL", "http://localhost:8100/")
    app = FastAPI()
    mount_ui(app, allowed_hosts=["test"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/ui/nothing-here")
    assert response.status_code == 404
    assert 'href="http://localhost:8100/benchmark/"' in response.text
    assert DEFAULT_SITE not in response.text


def test_the_default_address_is_the_public_website():
    assert UiSettings(_env_file=None).ui_site_url == DEFAULT_SITE


@pytest.mark.parametrize(
    "value",
    ["", "  ", "repolace.example.com", "//evil.example", "javascript:alert(1)", "ftp://example.com",
     "https://example.com/path", "https://user@example.com", "https://example.com?x=1", "https://example.com:port"],
)  # fmt: skip
def test_the_website_address_must_be_a_non_empty_http_origin(value):
    with pytest.raises(ValueError, match="ui_site_url"):
        UiSettings(ui_site_url=value, _env_file=None)
