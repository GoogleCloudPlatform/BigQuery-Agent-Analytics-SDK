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

"""Keeps the grafana.com listing README in step with the gallery export.

dashboards/grafana/gallery/GALLERY_README.md is the text pasted into the
listing's README on grafana.com. grafana.com stores &, < and > as HTML escapes
and then shows those escapes literally inside code spans, so the file avoids
the three characters. These tests also pin the intro and its standard
disclaimer and keep the constants, tested versions and query counts in step
with the export. They also check the supported Grafana range and query counts
in dashboards/grafana/README.md.
"""

import copy
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
GALLERY_DIRECTORY = ROOT / "dashboards" / "grafana" / "gallery"
README_TEXT = (GALLERY_DIRECTORY / "GALLERY_README.md").read_text(
    encoding="utf-8"
)
# Line breaks in the Markdown source don't matter for the checks below.
README_WORDS = " ".join(README_TEXT.split())
GRAFANA_README_LINES = (
    (GALLERY_DIRECTORY.parent / "README.md")
    .read_text(encoding="utf-8")
    .splitlines()
)
GRAFANA_README_WORDS = " ".join(
    word
    for line in GRAFANA_README_LINES
    for word in line.removeprefix("> ").replace("**", "").split()
)
GALLERY = json.loads(
    (GALLERY_DIRECTORY / "bqaa-dashboard.gallery.json").read_text(
        encoding="utf-8"
    )
)


def _walk(panels):
  for panel in panels:
    yield panel
    yield from _walk(panel.get("panels", []))


def _enabled_bigquery_targets(panels):
  for panel in _walk(panels):
    for target in panel.get("targets", []):
      if (
          target.get("rawSql")
          and not target.get("hide", False)
          and target.get("datasource", panel.get("datasource", {})).get("type")
          == "grafana-bigquery-datasource"
      ):
        yield panel, target


def _count_panel_queries(panels):
  return sum(1 for _ in _enabled_bigquery_targets(panels))


def test_readme_avoids_characters_grafana_com_escapes():
  assert re.findall(r"[&<>]", README_TEXT) == []


def test_readme_introduces_a_community_dashboard():
  intro = README_WORDS.split(" It shows:")[0]
  # The intro says who the dashboard is for; the disclaimer test below says
  # who does not stand behind it.
  assert "A community dashboard for the agent events" in intro
  # The first listing paired "Published by Google." with "Google does not
  # endorse it"; the experiment name stays out of public copy too.
  for phrase in ("published by", "endorse", "efficiency trial"):
    assert phrase not in README_WORDS.lower()


def test_readme_carries_the_standard_disclaimer():
  # Google's open source publishing guidelines ask for this sentence verbatim,
  # and the repository README carries it too (#661 item 1).
  disclaimer = "This is not an officially supported Google product."
  assert disclaimer in README_WORDS
  assert disclaimer in (ROOT / "README.md").read_text(encoding="utf-8")


LISTING_ID = "26278"


def test_docs_point_at_the_grafana_com_listing():
  # The published listing's ID never changes; #566 asked for it in the listing
  # README's import step and in the three READMEs that introduce the dashboard.
  assert f"enter `{LISTING_ID}`" in README_WORDS
  url = f"https://grafana.com/grafana/dashboards/{LISTING_ID}/"
  for path in (
      "dashboards/grafana/README.md",
      "dashboards/README.md",
      "README.md",
  ):
    assert url in (ROOT / path).read_text(encoding="utf-8"), path


def test_readme_constants_match_the_gallery_inputs():
  rows = dict(re.findall(r"^ *\| `(\w+)` \| `([^`]*)` \|", README_TEXT, re.M))
  inputs = {
      item["name"].removeprefix("VAR_").lower(): item["value"]
      for item in GALLERY["__inputs"]
      if item["type"] == "constant"
  }
  assert rows == inputs
  assert len(inputs) == 6
  assert "Fill in the six constants" in README_WORDS
  assert "Keep all six as" in README_WORDS


def test_readme_names_the_tested_versions():
  versions = {item["id"]: item["version"] for item in GALLERY["__requires"]}
  assert (
      f"Tested with Grafana {versions['grafana']} and"
      f" grafana-bigquery-datasource {versions['grafana-bigquery-datasource']}."
      in README_WORDS
  )


def test_readme_pins_the_supported_grafana_range():
  runner = (GALLERY_DIRECTORY.parent / "run_local.py").read_text(
      encoding="utf-8"
  )
  pin = re.search(r'^PLUGIN_VERSION = "([^"]+)"', runner, re.M).group(1)
  # This guards the documented range and pin. Offline we cannot verify the
  # plugin's grafanaDependency.
  assert pin == "3.3.1", "Recheck both READMEs against grafanaDependency"
  versions = ["11.6.11+", "12.0.10+", "12.1.7+", "12.2.5+"]
  assert (
      f"- Grafana {', '.join(versions[:-1])} or {versions[-1]}," in README_WORDS
  )
  assert (
      f"Grafana ≥ {versions[0].removesuffix('+')} (its"
      f" `grafanaDependency` also accepts {'/'.join(versions[1:])})"
      in GRAFANA_README_WORDS
  )


def test_readme_counts_the_dashboard_queries():
  panel_queries = _count_panel_queries(GALLERY["panels"])
  dropdowns = [
      variable
      for variable in GALLERY["templating"]["list"]
      if variable["type"] == "query"
  ]
  assert (
      f"has {panel_queries} panel queries and {len(dropdowns)} dropdown queries"
      in README_WORDS
  )
  assert (
      f"rerun all {panel_queries} panel queries and the {len(dropdowns)}"
      " dropdown queries" in GRAFANA_README_WORDS
  )


def test_panel_query_count_includes_a_second_enabled_target():
  panels = copy.deepcopy(GALLERY["panels"])
  panel, target = next(_enabled_bigquery_targets(panels))
  original_count = _count_panel_queries(panels)

  panel["targets"].append({**target, "refId": "B"})
  assert _count_panel_queries(panels) == original_count + 1

  panel["targets"].append({**target, "refId": "C", "hide": True})
  changed_count = _count_panel_queries(panels)
  assert changed_count == original_count + 1
  assert f"has {changed_count} panel queries" not in README_WORDS


def test_readme_covers_cost_and_access_setup():
  for needle in (
      "Max bytes billed",
      "partitioned on `timestamp`",
      "BigQuery API and Cloud Resource Manager API enabled",
      "`roles/bigquery.jobUser`",
      "`roles/bigquery.dataViewer`",
  ):
    assert needle in README_WORDS
