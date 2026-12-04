# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the browser-only Copilot preview in dashboards/power_bi/copilot."""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

from tests.test_power_bi_dashboard import _FORBIDDEN_VENDOR_NAMES

ROOT = Path(__file__).resolve().parents[1]
COPILOT = ROOT / "dashboards" / "power_bi" / "copilot"
SMOKE = ROOT / "tests" / "power_bi_copilot_smoke.js"
SOURCES = ("index.html", "styles.css", "app.js")


def _read(name):
  return (COPILOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", SOURCES)
def test_sources_carry_the_apache_header(name):
  assert "Licensed under the Apache License, Version 2.0" in _read(name)


@pytest.mark.parametrize("name", SOURCES + ("README.md",))
def test_no_vendor_names(name):
  text = _read(name).lower()
  for vendor in _FORBIDDEN_VENDOR_NAMES():
    assert vendor.lower() not in text, f"{name} contains '{vendor}'"


@pytest.mark.parametrize("name", SOURCES)
def test_loads_nothing_from_the_network(name):
  """Only the license header may contain a URL; nothing is fetched remotely."""
  text = _read(name)
  urls = re.findall(r"https?://[^\s\"'<>)]+", text)
  assert set(urls) <= {"https://www.apache.org/licenses/LICENSE-2.0"}, urls
  relative = _scheme_relative_urls(text)
  assert not relative, relative


def _scheme_relative_urls(text):
  """Returns scheme-relative references ("//host/path") found in `text`.

  These load over the network too. A reference counts:

  - after a quote or backtick, with any host;
  - after "=" or "(", with any host, directly (as in `src=//intranet/x.js`
    or `url(//intranet/bg.png)`) or after spaces when a path, port, query,
    fragment, quote, ")", or ">" follows (as in `url( //intranet/bg.png)`);
  - after whitespace, a comma, "=", or "(", when the host is dotted and is
    followed by a path, port, query, fragment, quote, ")", or ">" (as in the
    second candidate of `srcset="a.png 1x, //cdn.example.com/b.png 2x"`).

  A comment such as "//TODO", "const x = //TODO", or "//console.log(x)" isn't
  one, and the pattern never reads across a line break.
  """
  host = r"[\w-]+(?:\.[\w-]+)*"
  dotted = r"[\w-]+(?:\.[\w-]+)+"
  found = re.findall(
      rf"""(?:["'`]|[=(])(//{host})"""
      rf"""|[=(][ \t]+(//{host})(?=[/:?#>"'`)])"""
      rf"""|(?:^|[ \t,=(])(//{dotted})(?=[/:?#>"'`)])""",
      text,
      re.MULTILINE,
  )
  return [next(g for g in groups if g) for groups in found]


@pytest.mark.parametrize(
    "snippet",
    [
        "<img src=//cdn.example.com>",
        "'//cdn.example.com?v=1'",
        "'//cdn.example.com#x'",
        "`//cdn.example.com/x.js`",
        "'//intranet/beacon'",
        "url(//fonts.example.com/css)",
        "<script src=//intranet/x.js>",
        "<img src=//localhost/p.gif>",
        "<img src=//my_cdn.example.com/p.gif>",
        "url(//intranet/bg.png)",
        'srcset="a.png 1x, //cdn.example.com/b.png 2x"',
        'src=" //cdn.example.com/x.js"',
        "const u = //cdn.example.com/x.js;",
        'src=" //cdn.example.com?v=1"',
        'src=" //cdn.example.com#x"',
        "<img src= //cdn.example.com>",
        "url( //intranet/bg.png)",
        "<img src= //localhost/p.gif>",
    ],
)
def test_scheme_relative_pattern_catches(snippet):
  assert _scheme_relative_urls(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "  //TODO: tidy this up",
        "x = 1; //FIXME later",
        "// see the docs",
        "https://www.apache.org/licenses/LICENSE-2.0",
        "const re = /\\/\\//;",
        "//console.log('preview');",
        "  //app.js keeps this in sync",
        "const x = //TODO",
        "f( //TODO",
        "foo(\n//TODO later",
    ],
)
def test_scheme_relative_pattern_ignores(snippet):
  assert not _scheme_relative_urls(snippet), snippet


def test_stylesheet_imports_nothing():
  css = _read("styles.css").lower()
  assert "@import" not in css
  assert "url(" not in css


# Elements that load a URL when written as markup. An input loads one only
# as type=image, so it's matched separately.
_LOADING_TAGS = (
    "img|image|script|iframe|frame|audio|video|source|track|object|embed|link"
)


def _loading_markup(script):
  """Returns loading tags written as markup in `script`.

  A tag counts only when "<" is directly followed by the tag name and then
  whitespace, "/", ">", the end of a string, an escape such as "\\n", or a
  template placeholder, so comparisons such as "i < source.length" aren't
  markup.
  """
  end = r"""(?=[\s/>"'`\\]|\$\{)"""
  tags = re.findall(rf"<({_LOADING_TAGS}){end}", script, re.IGNORECASE)
  inputs = [
      m
      for m in re.finditer(r"<input\b", script, re.IGNORECASE)
      if _input_type(script, m.end()) == "image"
  ]
  return tags + ["input type=image"] * len(inputs)


# One attribute of a tag in script text: separated by whitespace or an
# escape such as "\n", with an optional value that is quoted (the quotes may
# be escaped, as in a JavaScript string) or bare. A template placeholder
# stands in for attributes.
_TAG_ATTR = re.compile(
    r"""(?:\s|\\[nrt])+(?:\$\{[^}]*\}|([A-Za-z_:][-\w:.]*)"""
    r"""(?:\s*=\s*(\\?"(?:[^"\\]|\\(?!"))*\\?"|\\?'(?:[^'\\]|\\(?!'))*\\?'"""
    r"""|[^\s"'`>\\]+))?)"""
)


def _input_type(script, pos):
  """Returns the type attribute of the <input> tag whose name ends at `pos`.

  Attributes are read one by one, so the result is the tag's own "type" (not
  "data-type"), and text that isn't attributes, such as `used<input && ok`,
  ends the tag. Returns None when the tag has no type.
  """
  while (m := _TAG_ATTR.match(script, pos)) is not None:
    name, value = m.group(1), m.group(2)
    if name and name.lower() == "type":
      return re.sub(r"""^\\?["']|\\?["']$""", "", value or "").lower()
    pos = m.end()
  return None


@pytest.mark.parametrize(
    "snippet",
    [
        "'<img src=p.gif>'",
        "`<image href=x>`",
        "'<input type=image src=x>'",
        "'<track src=x>'",
        "'<frame src=x>'",
        "'<img'",
        "'<img\\n src=x>'",
        "`<img${attrs}>`",
        '"<input type=\\"image\\" src=x>"',
        "'<input\\ntype=image src=x>'",
        '`<input\n  type="image" src=x>`',
        "'Search<input type=image src=/pixel>'",
        '\'<label>Search<input type="image" src="search.png"></label>\'',
        "`<input ${attrs} type=image>`",
        "'<input name=q TYPE=Image>'",
    ],
)
def test_loading_markup_pattern_catches(snippet):
  assert _loading_markup(snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "for (let i = 0; i < source.length; i++) {}",
        "// stop once kept < source.length",
        "if (a<source.length) {}",
        "'<input type=\"search\">'",
        "if (used<input && input < limit) {}",
        "if (used<input && ok) {\n  const type = 'image';\n}",
        "if (items[0]<input && ok) { type = 'image'; }",
        '\'<input type="file" data-type="image">\'',
        "'<input data-type=image>'",
    ],
)
def test_loading_markup_pattern_ignores(snippet):
  assert not _loading_markup(snippet), snippet


def test_script_has_no_regexp_lookbehind():
  # A RegExp lookbehind doesn't parse on Safari before 16.4, and a literal
  # one fails the whole script there.
  script = _read("app.js")
  assert "(?<=" not in script and "(?<!" not in script


def test_script_uses_no_network_apis():
  script = _read("app.js")
  apis = re.findall(
      r"\b(fetch\s*\(|XMLHttpRequest|WebSocket|EventSource|sendBeacon"
      r"|importScripts|import\s*\(|new\s+Image\b|new\s+Audio\b"
      r"|(?:Shared)?Worker\s*\(|serviceWorker)",
      script,
  )
  assert not apis, apis
  # Markup that loads a URL isn't written into the page (such as through
  # innerHTML); the charts are inline SVG.
  tags = _loading_markup(script)
  assert not tags, tags
  # Elements that can load a URL (img, script, iframe, ...) are never
  # created; the page only builds div and a elements.
  created = set(re.findall(r"createElement\s*\(\s*['\"`](\w+)['\"`]", script))
  assert created <= {"div", "a"}, created
  assert not re.search(
      r"createElement\s*\(",
      re.sub(r"createElement\s*\(\s*['\"`]\w+['\"`]\s*\)", "", script),
  ), "createElement with a computed tag"


def test_page_uses_only_local_assets():
  html = _read("index.html")
  assert re.findall(r'<script[^>]*src="([^"]+)"', html) == ["./app.js"]
  assert re.findall(r'<link[^>]*href="([^"]+)"', html) == ["./styles.css"]
  assert "<iframe" not in html.lower()


def test_every_element_id_the_script_reads_exists():
  ids = set(re.findall(r'id="([^"]+)"', _read("index.html")))
  script = _read("app.js")
  wanted = set(re.findall(r"getElementById\('([^']+)'\)", script))
  wanted |= set(re.findall(r"\$\('([^']+)'\)", script))
  assert wanted, "no element lookups found"
  assert wanted <= ids, sorted(wanted - ids)


@pytest.mark.parametrize("name", SOURCES + ("README.md",))
def test_whitespace_hygiene(name):
  text = _read(name)
  assert text.endswith("\n") and not text.endswith("\n\n"), name
  bad = [
      n for n, line in enumerate(text.splitlines(), 1) if line != line.rstrip()
  ]
  assert not bad, f"{name}: trailing whitespace on lines {bad}"


def test_smoke_run_in_node():
  node = shutil.which("node")
  if not node:
    pytest.skip("node is not installed")
  result = subprocess.run(
      [node, str(SMOKE), str(COPILOT / "app.js")],
      capture_output=True,
      text=True,
      timeout=120,
      check=False,
  )
  assert result.returncode == 0, result.stdout + result.stderr
