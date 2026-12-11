"""The public site: what it serves, what it must not serve, and the headers on every response."""

import json
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from repolace_api.config import SiteSettings
from repolace_api.site import content, create_site_app
from repolace_api.site.security import content_security_policy

HOST = "repolace.example.test"
ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.anyio


def site_client(**kwargs) -> httpx.AsyncClient:
    settings = SiteSettings(site_allowed_hosts=HOST, _env_file=None, **kwargs)
    app = create_site_app(settings)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{HOST}")


@pytest.mark.parametrize("path", ["/", "/pricing", "/benchmark/", "/retrieval-benchmark/", "/demo/", "/documentation/", "/privacy", "/terms", "/waitlist", "/waitlist/thanks"])
async def test_public_pages_render(path):
    async with site_client() as client:
        resp = await client.get(path)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "<h1" in resp.text


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/ui/repos"),
        ("GET", "/ui/static/app.css"),
        ("GET", "/repos"),
        ("POST", "/repos/00000000-0000-0000-0000-000000000000/tasks"),
        ("GET", "/tasks/00000000-0000-0000-0000-000000000000"),
        ("POST", "/github/webhook"),
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
    ],
)
async def test_private_surfaces_do_not_exist_on_the_public_app(method, path):
    async with site_client() as client:
        resp = await client.request(method, path, headers={"Origin": f"http://{HOST}"})
    assert resp.status_code in (404, 405)


async def test_wrong_host_is_refused_but_health_is_not():
    async with site_client() as client:
        bad = await client.get("/", headers={"Host": "evil.example"})
        health = await client.get("/healthz", headers={"Host": "evil.example"})
    assert bad.status_code == 400
    assert health.status_code == 200


async def test_health_reports_the_build_sha(monkeypatch):
    monkeypatch.setenv("REPOLACE_GIT_SHA", "0123456789abcdef0123456789abcdef01234567")
    async with site_client() as client:
        health = await client.get("/healthz")
    assert health.json() == {"status": "ok", "service": "site", "sha": "0123456789abcdef0123456789abcdef01234567"}


async def test_health_sha_defaults_to_unknown(monkeypatch):
    monkeypatch.delenv("REPOLACE_GIT_SHA", raising=False)
    async with site_client() as client:
        health = await client.get("/healthz")
    assert health.json() == {"status": "ok", "service": "site", "sha": "unknown"}


async def test_every_response_carries_security_headers_including_404():
    async with site_client() as client:
        for path in ("/", "/nope"):
            resp = await client.get(path)
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["x-frame-options"] == "DENY"
            csp = resp.headers["content-security-policy"]
            assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp
            assert "frame-ancestors 'none'" in csp


def test_csp_adds_turnstile_origin_only_when_enabled():
    assert "challenges.cloudflare.com" not in content_security_policy(turnstile=False)
    assert "challenges.cloudflare.com" in content_security_policy(turnstile=True)


async def test_pages_have_no_inline_style_or_script():
    async with site_client() as client:
        for path in ("/", "/pricing", "/benchmark/", "/retrieval-benchmark/", "/demo/"):
            html = (await client.get(path)).text
            assert " style=" not in html
            assert "<style" not in html
            assert "<script>" not in html and " onclick=" not in html


async def test_landing_headline_is_the_official_figure_with_its_interval_and_caveats():
    facts = content.load_facts()
    async with site_client() as client:
        html = (await client.get("/")).text
    assert f"{facts.rate:.1f}%" in html
    assert f"{facts.ci_low:.0f} to {facts.ci_high:.0f}%" in html
    assert "not a score" in html and "SWE-bench Verified" in html
    assert "not yet measured" in html
    # The hand-pooled figure must not be the landing page's number, in either form.
    assert f"{facts.combined_rate:.1f}%" not in html
    pooled = f"{facts.combined_passed}", f"{facts.planned}"
    assert "/".join(pooled) not in html and " of ".join(pooled) not in html
    assert f"{facts.passed}/{facts.planned}" in html


async def test_benchmark_report_headlines_the_official_run_and_labels_the_substitution():
    async with site_client() as client:
        redirect = await client.get("/benchmark")
        page = await client.get("/benchmark/")
        data = await client.get("/benchmark/data/report.json")
        hero = await client.get("/benchmark/js/hero.js")
    assert redirect.status_code in (301, 302, 307, 308) and redirect.headers["location"].endswith("/benchmark/")
    assert 'the hidden tests <span class="n">29</span> times' in page.text
    assert "29 of 54" in page.text and "35 of 54" not in page.text
    sweep4 = next(r for r in data.json()["runs"] if r["id"] == "sweep-4")
    assert (sweep4["headline"]["passed"], sweep4["headline"]["planned"]) == (29, 54)
    assert 'D.runs["sweep-4"]' in hero.text and "hand-stated substitution" in hero.text


def _text(fragment: str) -> str:
    return " ".join(re.sub(r"<[^>]*>", " ", fragment).split())


async def test_benchmark_summary_opens_on_the_official_figure_with_its_caveats():
    async with site_client() as client:
        page = (await client.get("/benchmark/")).text
    summary = page[page.index('class="wrap bm-summary"') : page.index('<nav class="subnav"')]
    assert page.count("<h1") == 1 and ">29 of 54 attempts passed</h1>" in summary
    intro = _text(summary[: summary.index("</section>")])
    for needed in ("SWE-bench Verified", "53.7%", "35 to 72%", "probably seen", "first measurement, not a score", "pull requests was not measured"):
        assert needed in intro, needed
    # The hand-built substitution's rate is never part of the summary.
    assert "64.8" not in summary


def test_benchmark_summary_figures_are_the_recorded_ones_on_the_rows_they_belong_to():
    """The summary is typed HTML, so every figure in it is rebuilt here from the committed data."""
    results = json.loads(content.DATA_FILE.read_text())
    replication = json.loads((ROOT / "BENCHMARK" / "data" / "replication.json").read_text())
    figures = {f["label"]: f for f in replication["figures"]}
    html = (Path(content.DATA_FILE).parents[1] / "benchmark_site" / "index.html").read_text()
    rows = {}
    for row in re.findall(r"<tr><th scope=\"row\">(.*?)</tr>", html, re.DOTALL):
        name, rest = row.split("<span", 1)
        note, cells = rest.split("</th>", 1)
        rows[name] = (_text("<span" + note), [_text(c) for c in re.findall(r"<td>(.*?)</td>", cells)])
    none = ["Not reported"] * 3

    def interval(low, high, scale=1, places=1):
        return f"{round(low * scale, places):g} to {round(high * scale, places):g}%"

    def money(cost):
        return [f"${cost['mean_cost_usd']:.2f}", f"${cost['cost_per_pass_usd']:.2f}", f"{cost['median_latency_s']:,.0f} s"]

    official = results["headlines"]["sweep4_official"]
    assert rows["Headline (sweep-4)"][1] == [f"{official['passed']}/{official['planned']}", interval(*official["boot_ci_instances"], places=0), *none]
    # Cost and time belong to the 54 final rows (the substitution), never to the official 29/54 row.
    final = results["headlines"]["combined_final_outcomes"]
    note, cells = rows["Headline, lost rows re-run"]
    assert "Substituted by hand" in note
    assert cells == [f"{final['passed']}/{final['planned']}", interval(*final["boot_ci_instances"], places=0),
                     f"${results['cost']['final_rows']['mean']:.2f}", f"${results['cost']['usd_per_pass_final_rows']:.2f}",
                     f"{results['latency_s']['final_rows']['median']:,.0f} s"]
    six = figures["sweep-6 official"]
    assert rows["Repeat (sweep-6)"][1] == [f"{six['passed']}/{six['planned']}", interval(*six["ci_bootstrap_instances"], scale=100), *none]
    substituted = figures["sweep-6 substituted"]
    note, cells = rows["Repeat, lost rows re-run"]
    assert "Substituted by hand" in note
    assert cells == [f"{substituted['passed']}/{substituted['planned']}", interval(*substituted["ci_bootstrap_instances"], scale=100),
                     *money(replication["cost"]["sweep-6 substituted"])]
    # sweep-pr-1's report is not committed; docs/operations.md records it.
    recorded = (ROOT / "docs" / "operations.md").read_text()
    assert rows["With pull requests (sweep-pr-1)"][1] == ["11/18", "39 to 83%", "$0.64", "$1.04", "896 s"]
    for needed in ("11 of 18 (61%)", "39 to 83%", "$0.64 mean per task", "$1.04 per pass", "median 896 s"):
        assert needed in recorded, needed

    # The note quotes the first retrieval grid, the one the report below it draws.
    grid = json.loads((ROOT / "BENCHMARK" / "data" / "retrieval.json").read_text())["tables"]
    cells = {row[0]: row[-1] for row in grid["By embedding strategy (all repositories pooled)"]["rows"]}
    gains = [float(m.group(1)) for row in grid["Reading the grid"]["rows"] if (m := re.match(r"\+([\d.]+) pp", row[2]))]
    retrieval = _text(html[html.index('id="note-retrieval"') : html.index('id="note-stops"')])
    assert f"gained {max(gains)} points of chunk MRR over a {cells['truncate / truncate']} baseline" in retrieval
    later = json.loads((Path(content.DATA_FILE).parents[1] / "retrieval_site" / "data" / "retrieval.json").read_text())
    assert later["switch_rule"]["any_met"] is False and "same verdict" in retrieval

    stops = html[html.index('id="note-stops"') :]
    assert f"{results['stop_reason']['step_cap_share']:.0f}% of the 54 tasks" in stops and "lost rows re-run" in stops
    # The bars are drawn from the same three results, as SVG attributes.
    drawn = [tuple(map(float, m)) for m in re.findall(r'class="bm-ci" x="([\d.]+)%" y="6" width="([\d.]+)%".*?\n\s*<rect class="bm-point" x="([\d.]+)%"', html)]
    expected = [(low, high, rate) for low, high, rate in (
        (*official["boot_ci_instances"], official["rate"]),
        (*(round(v * 100, 1) for v in six["ci_bootstrap_instances"]), round(six["rate"] * 100, 1)),
        (39, 83, 61),
    )]
    assert [(low, round(low + width, 1), rate) for low, width, rate in drawn] == expected


async def test_pricing_is_labelled_preview_and_has_no_checkout():
    async with site_client() as client:
        html = (await client.get("/pricing")).text
    assert "preview" in html.lower()
    assert "billing is not open" in html.lower() or "nobody can be charged" in html.lower()
    for name in ("Free", "Hobby", "Pro", "Team"):
        assert name in html
    assert "stripe" not in html.lower() and "checkout" not in html.lower()


def test_snapshot_matches_benchmark_sources_when_present():
    src = ROOT / "BENCHMARK" / "analysis" / "results.json"
    if not src.exists():
        pytest.skip("BENCHMARK/ not in this checkout")
    assert json.loads(src.read_text()) == json.loads(content.DATA_FILE.read_text()), "run scripts/snapshot_benchmark.py"


def test_benchmark_static_site_is_csp_clean():
    """No inline script or style, no remote origin: the report must run under the site's own CSP."""
    root = Path(content.DATA_FILE).parents[1] / "benchmark_site"
    html = (root / "index.html").read_text()
    assert "<style" not in html and " style=" not in html
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []  # every <script> has a src
    for name in ["index.html", "style.css", *[p.relative_to(root).as_posix() for p in (root / "js").glob("*.js") if "vendor" not in p.parts]]:
        text = (root / name).read_text()
        assert "http://" not in text and "https://cdn" not in text and "cdnjs" not in text, name
    for p in (root / "js").glob("*.js"):
        if "vendor" in p.parts:
            continue
        # a style attribute must go through el()'s CSSOM path, never be markup in a string
        assert 'style="' not in p.read_text(), p.name


def test_site_does_not_import_the_private_routers():
    code = (
        "import sys; import repolace_api.site.main; "
        "bad=[m for m in sys.modules if m.startswith(('repolace_api.routes','repolace_api.ui','repolace_api.publisher'))]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr


async def test_retrieval_report_is_served_with_its_data_and_never_synthetic():
    async with site_client() as client:
        redirect = await client.get("/retrieval-benchmark")
        page = await client.get("/retrieval-benchmark/")
        data = await client.get("/retrieval-benchmark/data/retrieval.json")
        schema = await client.get("/retrieval-benchmark/data/retrieval.schema.json")
        shared = [await client.get(p) for p in ("/benchmark/js/core.js", "/benchmark/js/vendor/d3.min.js", "/benchmark/style.css")]
    assert redirect.status_code in (301, 302, 307, 308) and redirect.headers["location"].endswith("/retrieval-benchmark/")
    assert page.status_code == 200 and 'href="/benchmark/"' in page.text
    assert data.json()["status"] in ("ready", "awaiting") and data.json()["synthetic"] is False
    assert schema.status_code == 200 and all(r.status_code == 200 for r in shared)


def test_retrieval_static_site_is_csp_clean_and_borrows_only_from_the_benchmark_site():
    root = Path(content.DATA_FILE).parents[1] / "retrieval_site"
    html = (root / "index.html").read_text()
    assert "<style" not in html and " style=" not in html
    assert re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html) == []
    files = ["index.html", "style.css", *[p.relative_to(root).as_posix() for p in (root / "js").glob("*.js")]]
    for name in files:
        text = (root / name).read_text()
        assert "http://" not in text and "https://" not in text and "cdnjs" not in text, name
        if name.endswith(".js"):
            assert 'style="' not in text, name
    benchmark = root.parent / "benchmark_site"
    for ref in set(re.findall(r'"(/benchmark/[^"]+)"', "".join((root / n).read_text() for n in files))) | {"/benchmark/style.css"}:
        assert (benchmark / ref.removeprefix("/benchmark/")).is_file(), ref


async def test_the_two_reports_link_to_each_other():
    async with site_client() as client:
        retrieval_js = (await client.get("/retrieval-benchmark/js/main.js")).text
        benchmark_js = (await client.get("/benchmark/js/main.js")).text
    assert 'href="/benchmark/"' in retrieval_js
    assert 'href="/retrieval-benchmark/"' in benchmark_js


async def test_the_landing_hero_video_can_be_stopped_and_does_not_load_until_it_plays():
    """Same contract as the demo page's video: moving content needs a way to stop it (WCAG 2.2.2)."""
    async with site_client() as client:
        html = (await client.get("/")).text
        video = await client.get("/assets/hero-v1.mp4", headers={"Range": "bytes=0-15"})
        poster = await client.get("/assets/hero-v1-poster.jpg")
    tags = re.findall(r"<video\b[^>]*>", html)
    assert len(tags) == 1
    for needed in ("muted", "loop", "playsinline", 'preload="none"', 'poster="/assets/hero-v1-poster.jpg"'):
        assert needed in tags[0], needed
    assert "controls" not in tags[0] and "autoplay" not in tags[0]  # hero.js starts it, and only when on screen
    assert re.search(r'\swidth="\d+"', tags[0]) and re.search(r'\sheight="\d+"', tags[0])
    assert 'id="hero-toggle"' in html and "Pause video" in html
    assert video.status_code == 206 and "video/mp4" in video.headers["content-type"]
    assert poster.status_code == 200 and poster.content[:3] == b"\xff\xd8\xff"
    static = ROOT / "api" / "repolace_api" / "site" / "static"
    script = (static / "hero.js").read_text()
    assert "prefers-reduced-motion" in script and "IntersectionObserver" in script and ".play()" in script
    assert (static / "hero-v1.mp4").stat().st_size < 2 * 1024 * 1024
    assert (static / "hero-v1-poster.jpg").stat().st_size < 200 * 1024


async def test_the_landing_run_card_is_the_demo_run_and_states_nothing_the_replay_does_not():
    site = ROOT / "api" / "repolace_api" / "site"
    demo = json.loads((site / "demo_site" / "data" / "demo.json").read_text())
    facts = content.load_demo_facts()
    after = demo["test_runs"][-1]
    assert (facts.after_passed, facts.after_failed) == (after["passed_count"], after["failed_count"])
    assert facts.pr_url == demo["pr_url"]
    assert (facts.lines_added, facts.lines_removed, facts.files_changed) == (16, 1, 1)
    async with site_client() as client:
        html = (await client.get("/")).text
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
    values = (
        f"Pull request #{facts.pr_number} opened",
        f"{facts.duration_min} min {facts.duration_sec:02d} s",
        f"${facts.cost_usd:.2f}",
        f"{facts.after_passed} passed, {facts.after_failed} failed",
        f"+{facts.lines_added} \u2212{facts.lines_removed}",
    )
    for phrase in (*values, "not a success rate", "a flaw no test covers"):
        assert phrase in text, phrase
    assert f'href="{demo["pr_url"]}"' in html and f'href="{demo["issue"]["url"]}"' in html
    assert 'href="/demo/">See a real run</a>' in html and 'href="/demo/">Open the full run</a>' in html
    # None of the run's figures is typed into the template.
    template = (site / "templates" / "landing.html").read_text()
    for value in values:
        assert value not in template, value


async def test_the_landing_cost_and_time_are_labelled_as_the_rerun_rows():
    """Cost and time are computed on the final rows (lost runs run again), not on the headline's run."""
    results = content.load_results()
    facts = content.load_facts()
    assert facts.cost_per_pass_final == results["cost"]["usd_per_pass_final_rows"]
    assert facts.latency_median_s == round(results["latency_s"]["final_rows"]["median"])
    async with site_client() as client:
        html = (await client.get("/")).text
    cards = re.findall(r'<li class="card card-pad">(.*?)</li>', html, re.DOTALL)
    assert len(cards) == 3
    assert f"{facts.passed}/{facts.planned}" in cards[0] and "re-run" not in cards[0]
    assert f"${facts.cost_mean:.2f}" in cards[1] and f"${facts.cost_per_pass_final:.2f} per pass, with lost runs re-run" in cards[1]
    assert f"{facts.latency_median_min} min" in cards[2] and f"{facts.latency_median_s:,} seconds, with lost runs re-run" in cards[2]
    assert f"counts {facts.lost_rows} runs lost to a provider rate limit as failures" in html


async def test_the_landing_waitlist_box_keeps_consent_and_privacy_and_says_python_only():
    async with site_client() as client:
        html = (await client.get("/")).text
    box = html[html.index('<section class="joinbox" id="waitlist"') : html.index("</main>")]
    for needed in ('action="/waitlist"', 'name="website"', 'name="consent" type="checkbox" value="yes" required', 'href="/privacy"'):
        assert needed in box, needed
    assert "Python repositories only" in html


@pytest.mark.parametrize(
    "kwargs, location",
    [
        ({}, "https://app-repolace.rounakkumarsingh.com/ui/repos"),
        ({"site_app_url": "https://app.example.test"}, "https://app.example.test/ui/repos"),
        ({"site_app_url": "http://localhost:8000/"}, "http://localhost:8000/ui/repos"),
        ({"site_app_url": ""}, "/waitlist"),  # the off switch
    ],
)
async def test_sign_in_redirects_to_the_app_or_to_the_waitlist(kwargs, location, monkeypatch):
    monkeypatch.delenv("SITE_APP_URL", raising=False)
    async with site_client(**kwargs) as client:
        resp = await client.get("/sign-in")
    assert resp.status_code == 303
    assert resp.headers["location"] == location


async def test_an_empty_site_app_url_in_the_environment_turns_sign_in_off(monkeypatch):
    monkeypatch.setenv("SITE_APP_URL", "")
    async with site_client() as client:
        resp = await client.get("/sign-in")
    assert resp.headers["location"] == "/waitlist"


@pytest.mark.parametrize(
    "value",
    [
        "app.example.test",
        "//app.example.test",
        "javascript:alert(1)",
        "ftp://app.example.test",
        "https://",
        "https://app.example.test/ui",
        "https://app.example.test?next=x",
        "https://app.example.test#x",
        "https://user@app.example.test",
        "https://app.example.test:nope",
        "https://app.example.test\\@evil.example",
        "https://app.exa mple.test",
    ],
)
def test_site_app_url_must_be_an_http_origin(value):
    with pytest.raises(ValueError, match="site_app_url"):
        SiteSettings(site_app_url=value, _env_file=None)


async def test_the_header_offers_sign_in_and_the_footer_keeps_the_other_pages():
    async with site_client() as client:
        html = (await client.get("/")).text
    header = html[html.index('<header class="topbar">') : html.index("</header>")]
    footer = html[html.index('<footer class="foot">') : html.index("</footer>")]
    assert 'href="/sign-in"' in header and "with GitHub" in header
    menu = header[header.index('class="menu-list"') : header.index("</details>")]
    for link in ('href="/pricing"', 'href="/demo/"', 'href="/waitlist"'):
        assert link in menu and link in footer, link


async def test_the_footer_links_to_the_source_through_a_local_redirect():
    async with site_client() as client:
        assert 'href="/source"' in (await client.get("/")).text
        resp = await client.get("/source")
    assert (resp.status_code, resp.headers["location"]) == (303, "https://github.com/repolace/repolace")
