# Vendored static assets

Nothing here is fetched at runtime: the UI is served same-origin with a
`default-src 'self'` Content-Security-Policy, so every asset is a file in this
directory. No node build exists; to upgrade an asset, download the pinned URL
for the new version, update this table and the template references together.

| file | what | version | source | sha256 |
|---|---|---|---|---|
| `vendor/htmx.min.js` | htmx | 2.0.4 | https://cdn.jsdelivr.net/npm/htmx.org@2.0.4/dist/htmx.min.js | `e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447` |
| `fonts/fraunces-latin-opsz-normal.woff2` | Fraunces (headings), latin subset | variable, as copied | `../../site/benchmark_site/fonts/fraunces-latin-opsz-normal.woff2` | see the font hashes below |
| `fonts/geist-latin-wght-normal.woff2` | Geist (UI text), latin subset | variable, as copied | `../../site/benchmark_site/fonts/geist-latin-wght-normal.woff2` | see the font hashes below |
| `fonts/geist-mono-latin-wght-normal.woff2` | Geist Mono (machine values), latin subset | variable, as copied | `../../site/benchmark_site/fonts/geist-mono-latin-wght-normal.woff2` | see the font hashes below |
| `fonts/OFL.txt` | SIL Open Font License 1.1, all three fonts | | the three `LICENSE-*.txt` files beside the sources, concatenated | |

The three fonts are byte-identical copies of the public site's, so both sites look the same without the app
reading anything from the site; `api/tests/test_site_design.py` fails if a copy differs.

htmx is configured with `allowEval: false`, `allowScriptTags: false`, `selfRequestsOnly: true` and `includeIndicatorStyles: false`
(a `<meta name="htmx-config">` in the base template): the first keeps it from
using `new Function`, `allowScriptTags` and `selfRequestsOnly` stop a swapped response from running script or htmx from calling another origin; the last keeps it from injecting an inline `<style>`,
which the CSP would block.

Only the latin subset is shipped. U+2192 (the right arrow) is not in it, so the
templates draw arrows as inline SVG. Other glyphs outside the subset fall back
to the system font.

## Font sha256

| file | sha256 |
|---|---|
| `fonts/fraunces-latin-opsz-normal.woff2` | `7234ed860a9cc83045413c4faee63c960a8f2d1917adcf728119307d56e0d783` |
| `fonts/geist-latin-wght-normal.woff2` | `19f9c92546aa300c312235e3125af1b81394d8db9a4bc4a425cd5b641d2d54e1` |
| `fonts/geist-mono-latin-wght-normal.woff2` | `684ad5b531f81d43c1e8c7038262d5db7cdc1f68006e04d6c7769efa8d33c8cc` |
