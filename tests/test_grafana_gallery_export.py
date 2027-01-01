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

"""Keeps the Grafana gallery export in step with the main dashboard.

dashboards/grafana/gallery/bqaa-dashboard.gallery.json is
bqaa-dashboard.json as Grafana's "Export for sharing externally" writes it, for the
grafana.com listing. Nothing regenerates it, so these tests diff the two files
and fail on any difference that the export does not explain:

1. Panels, variables and dashboard settings must be identical, except for the
   rewrites allowed below: defaults Grafana fills in (FILLED_DEFAULTS, with
   their exact values), schema-migration changes (_panel_change_allowed), and
   the export's own changes (constants and the data source become __inputs
   references, query variables lose their saved state). Panels keep their
   order and nesting and variables their order, so a duplicate cannot hide
   behind the entry it shadows. Leaf values and types must match.
2. Export-only rules: no top-level id; __requires lists only Grafana 12.3.4 or
   later and the BigQuery plugin version that run_local.py pins; __inputs is
   exactly the DS_BIGQUERY input, labelled "BigQuery", and the six VAR_*
   inputs with the dashboard's labels and the placeholder defaults; the data
   source binds only through the datasource variable, so every BigQuery
   reference keeps ${datasource}.
3. Sanitization: no saved variable state beyond those references, and no URLs,
   credentials, host names or IP addresses anywhere in the file.
"""

import collections
import copy
import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
GRAFANA = ROOT / "dashboards" / "grafana"
DASHBOARD_PATH = GRAFANA / "bqaa-dashboard.json"
GALLERY_PATH = GRAFANA / "gallery" / "bqaa-dashboard.gallery.json"
DASHBOARD = json.loads(DASHBOARD_PATH.read_text(encoding="utf-8"))
GALLERY_TEXT = GALLERY_PATH.read_text(encoding="utf-8")
GALLERY = json.loads(GALLERY_TEXT)
BIGQUERY_PLUGIN = "grafana-bigquery-datasource"
DATASOURCE_TYPES = {
    "${datasource}": BIGQUERY_PLUGIN,
    "-- Dashboard --": "datasource",
    "-- Grafana --": "grafana",
}
# The exporter names and labels the input after the exporting data source, so
# anything else would publish that instance's data source name.
DATASOURCE_INPUT = {
    "name": "DS_BIGQUERY",
    "label": "BigQuery",
    "description": "",
    "type": "datasource",
    "pluginId": BIGQUERY_PLUGIN,
    "pluginName": "Google BigQuery",
}
# Grafana 12.3.0 to 12.3.3 cannot make this export (grafana/grafana#113319).
MIN_GRAFANA = (12, 3, 4)
# The sanitized constant values the gallery inputs must carry.
PLACEHOLDERS = {
    "project": "my-project",
    "dataset": "agent_analytics",
    "table": "agent_events",
    "view_prefix": "adk_",
    "price_per_1m_input_tokens": "1.25",
    "price_per_1m_output_tokens": "5.00",
}
# Keys the exporter drops when they hold Grafana's default.
VARIABLE_DEFAULTS = {"hide": 0, "skipUrlSync": False, "sort": 0}
DASHBOARD_DEFAULTS = {"liveNow": False}
# Keys the exporter adds at the top level, with the only values allowed.
DASHBOARD_ADDITIONS = {"__elements": {}, "preload": False, "weekStart": ""}
# Defaults Grafana 12.3 writes into panels on export, with their values. A
# re-export from another Grafana version may need this table updated.
_DEFAULTS = ("fieldConfig", "defaults")
_CUSTOM = _DEFAULTS + ("custom",)
FILLED_DEFAULTS = {
    _DEFAULTS + ("mappings",): [],
    _DEFAULTS
    + ("thresholds",): {
        "mode": "absolute",
        "steps": [
            {"color": "green", "value": 0},
            {"color": "red", "value": 80},
        ],
    },
    _CUSTOM + ("axisBorderShow",): False,
    _CUSTOM + ("axisCenteredZero",): False,
    _CUSTOM + ("axisColorMode",): "text",
    _CUSTOM + ("axisLabel",): "",
    _CUSTOM + ("axisPlacement",): "auto",
    _CUSTOM + ("barAlignment",): 0,
    _CUSTOM + ("barWidthFactor",): 0.6,
    _CUSTOM + ("hideFrom",): {"legend": False, "tooltip": False, "viz": False},
    _CUSTOM + ("insertNulls",): False,
    _CUSTOM + ("inspect",): False,
    _CUSTOM + ("lineInterpolation",): "linear",
    _CUSTOM + ("pointSize",): 5,
    _CUSTOM + ("scaleDistribution",): {"type": "linear"},
    _CUSTOM + ("showValues",): False,
    _CUSTOM + ("thresholdsStyle",): {"mode": "off"},
    ("options", "barRadius"): 0,
    ("options", "fullHighlight"): False,
    ("options", "legend", "calcs"): [],
    ("options", "percentChangeColorMode"): "standard",
    ("options", "showPercentChange"): False,
    ("options", "stacking"): "none",
    ("options", "tooltip", "hideZeros"): False,
    ("options", "wideLayout"): True,
    ("options", "xTickLabelSpacing"): 0,
}
# Grafana 12.3 replaces a table's options.footer with
# fieldConfig.defaults.custom.footer when it migrates the panel, and it
# migrates only the panels on screen during the export (panel 22 in a 1600x900
# window). A hidden footer migrates to no reducers: the dashboard's "sum" is
# dropped, not moved, which changes nothing on screen because the footer was
# never shown. This exact pair is the only footer change allowed.
HIDDEN_FOOTER = {"countRows": False, "reducer": ["sum"], "show": False}
MIGRATED_FOOTER = {"reducers": []}
# Host names: dotted labels ending in a suffix that public or internal hosts
# use. The file's other dotted words (README.md, the *.py and *.sql paths,
# JSON paths such as $.usage.prompt) end in something else.
HOST = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|app|cloud|internal|local"
    r"|localdomain|lan|corp|intranet|goog|googleplex)\b",
    re.IGNORECASE,
)
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
GRAFANA_VERSION = next(
    (
        r.get("version")
        for r in GALLERY.get("__requires", [])
        if r.get("id") == "grafana"
    ),
    None,
)


def _diff(source, gallery, path=()):
  """Yields (kind, path, source value, gallery value) for every difference.

  Lists must match in length and order. Leaves must match in type and value,
  so integers, floats and booleans compare as distinct types.
  """
  if isinstance(source, dict) and isinstance(gallery, dict):
    for key in sorted(set(source) | set(gallery)):
      sub = path + (key,)
      if key not in source:
        yield "added", sub, None, gallery[key]
      elif key not in gallery:
        yield "removed", sub, source[key], None
      else:
        yield from _diff(source[key], gallery[key], sub)
  elif (
      isinstance(source, list)
      and isinstance(gallery, list)
      and len(source) == len(gallery)
  ):
    for index, (old, new) in enumerate(zip(source, gallery)):
      yield from _diff(old, new, path + (index,))
  elif type(source) is not type(gallery) or source != gallery:
    yield "changed", path, source, gallery


def _same(source, gallery):
  """True when the two values are equal, JSON types included."""
  return next(_diff(source, gallery), None) is None


def _get(node, path):
  """The value at ``path``, or None when any key on the way is missing."""
  for key in path:
    if not isinstance(node, dict) or key not in node:
      return None
    node = node[key]
  return node


def _walk(panels, parent=None):
  """Yields (parent panel id, panel) for every panel, depth first."""
  for panel in panels:
    yield parent, panel
    yield from _walk(panel.get("panels", []), panel["id"])


def _layout(dashboard):
  """Every panel's id, parent id and whether it holds a panels list, in order."""
  return [
      (panel["id"], parent, "panels" in panel)
      for parent, panel in _walk(dashboard["panels"])
  ]


def _panels(dashboard):
  return {
      panel["id"]: {
          key: value for key, value in panel.items() if key != "panels"
      }
      for _, panel in _walk(dashboard["panels"])
  }


def _names(items):
  return [item["name"] for item in items]


def _variables(dashboard):
  return {v["name"]: v for v in dashboard["templating"]["list"]}


def _version(text):
  return tuple(
      int(part) for part in re.match(r"(\d+)\.(\d+)\.(\d+)", text).groups()
  )


def _plugin_pin():
  text = (GRAFANA / "run_local.py").read_text(encoding="utf-8")
  return re.search(r'^PLUGIN_VERSION = "([^"]+)"', text, re.M).group(1)


def _datasource_refs(node):
  """Yields the uid of every data source reference and rejects invalid ones."""
  if isinstance(node, dict):
    if "datasource" in node:
      ref = node["datasource"]
      assert isinstance(ref, dict), f"expected a datasource object: {ref!r}"
      uid = ref.get("uid")
      assert (
          isinstance(uid, str) and uid in DATASOURCE_TYPES
      ), f"invalid datasource uid: {uid!r}"
      expected = DATASOURCE_TYPES[uid]
      kind = ref.get("type")
      assert isinstance(kind, str) and kind == expected, (
          f"invalid datasource type for uid {uid!r}: "
          f"expected {expected!r}, got {kind!r}"
      )
      yield uid
    for value in node.values():
      yield from _datasource_refs(value)
  elif isinstance(node, list):
    for value in node:
      yield from _datasource_refs(value)


def _runtime_datasource_refs(dashboard):
  """Requires data sources on runtime entries and checks every reference."""
  for _, panel in _walk(dashboard["panels"]):
    panel_id = panel["id"]
    if "targets" in panel:
      assert "datasource" in panel, f"missing datasource on panel {panel_id}"
    for index, target in enumerate(panel.get("targets", [])):
      assert (
          "datasource" in target
      ), f"missing datasource on panel {panel_id} target {index}"
  for variable in dashboard["templating"]["list"]:
    if variable["type"] == "query":
      assert (
          "datasource" in variable
      ), f"missing datasource on query variable {variable['name']!r}"
  for index, annotation in enumerate(
      dashboard.get("annotations", {}).get("list", [])
  ):
    assert (
        "datasource" in annotation
    ), f"missing datasource on annotation {index}"
  yield from _datasource_refs(dashboard)


def _footer_migrated(source, gallery):
  """True when a table's hidden footer became the migrated one, and only that."""
  return (
      source["type"] == "table"
      and _same(_get(source, ("options", "footer")), HIDDEN_FOOTER)
      and _get(gallery, ("options", "footer")) is None
      and _same(_get(gallery, _CUSTOM + ("footer",)), MIGRATED_FOOTER)
  )


def _panel_change_allowed(source, gallery, kind, path, old, new):
  """True for the rewrites Grafana's export and schema migration make."""
  if kind == "added":
    if path == _CUSTOM + ("footer",):
      return _footer_migrated(source, gallery)
    if path in FILLED_DEFAULTS:
      return _same(new, FILLED_DEFAULTS[path])
    if path == ("pluginVersion",):
      return _same(new, GRAFANA_VERSION)
    # A percentunit field is bounded to 0..1.
    if path in (
        ("fieldConfig", "defaults", "min"),
        ("fieldConfig", "defaults", "max"),
    ):
      unit = _get(source, _DEFAULTS + ("unit",))
      return unit == "percentunit" and _same(new, 0 if path[-1] == "min" else 1)
    return False
  # The base threshold step (-Infinity, saved as null) is written as 0 or
  # dropped.
  if path == ("fieldConfig", "defaults", "thresholds", "steps", 0, "value"):
    return old is None and (kind == "removed" or _same(new, 0))
  # A hidden table footer gives way to the migrated one (see HIDDEN_FOOTER).
  if path == ("options", "footer"):
    return kind == "removed" and _footer_migrated(source, gallery)
  # Series hidden from the viz are hidden from the tooltip too.
  if (
      kind == "changed"
      and len(path) == 7
      and path[:2] == ("fieldConfig", "overrides")
      and path[3] == "properties"
      and path[5:] == ("value", "tooltip")
  ):
    prop = source["fieldConfig"]["overrides"][path[2]]["properties"][path[4]]
    return (
        prop["id"] == "custom.hideFrom"
        and prop["value"].get("viz") is True
        and old is False
        and new is True
    )
  return False


def _variable_change_allowed(variable, kind, path, old, new):
  """True for the export's own rewrites of a variable."""
  if kind == "removed" and len(path) == 1 and path[0] in VARIABLE_DEFAULTS:
    return _same(old, VARIABLE_DEFAULTS[path[0]])
  if variable["type"] == "constant":
    ref = "${VAR_" + variable["name"].upper() + "}"
    if path in (
        ("query",),
        ("current", "text"),
        ("current", "value"),
        ("options", 0, "text"),
        ("options", 0, "value"),
    ):
      return kind == "changed" and _same(new, ref)
    if path == ("options", 0, "selected"):
      return new is False
  # The datasource variable gets the DS_* reference and query variables lose
  # their selection; the exact results are checked below.
  if variable["type"] == "datasource" and path[:1] == ("current",):
    return kind == "added"
  if variable["type"] == "query" and path[:1] == ("current",):
    return kind == "removed"
  return False


DASHBOARD_PANELS = _panels(DASHBOARD)
GALLERY_PANELS = _panels(GALLERY)
DASHBOARD_VARIABLES = _variables(DASHBOARD)
GALLERY_VARIABLES = _variables(GALLERY)
QUERY_VARIABLES = [
    n for n, v in GALLERY_VARIABLES.items() if v["type"] == "query"
]


def test_gallery_has_the_dashboard_panels_in_order():
  # Ids in order with their parents. A duplicate panel, or Trace detail moved
  # into a row or under another panel (where viewPanel=19 would not find it),
  # changes this list even where flattening the panels would hide it.
  assert _layout(GALLERY) == _layout(DASHBOARD)
  ids = [panel_id for panel_id, _, _ in _layout(DASHBOARD)]
  assert len(ids) == len(set(ids))


@pytest.mark.parametrize("panel_id", list(DASHBOARD_PANELS))
def test_gallery_panel_matches_the_dashboard(panel_id):
  source, gallery = DASHBOARD_PANELS[panel_id], GALLERY_PANELS[panel_id]
  unexplained = [
      (kind, path, old, new)
      for kind, path, old, new in _diff(source, gallery)
      if not _panel_change_allowed(source, gallery, kind, path, old, new)
  ]
  assert unexplained == []


def test_gallery_has_the_dashboard_variables_in_order():
  # Names in order, duplicates included.
  source = _names(DASHBOARD["templating"]["list"])
  assert _names(GALLERY["templating"]["list"]) == source
  assert len(set(source)) == len(source)
  assert set(GALLERY["templating"]) == set(DASHBOARD["templating"]) == {"list"}


@pytest.mark.parametrize("name", list(DASHBOARD_VARIABLES))
def test_gallery_variable_matches_the_dashboard(name):
  source = DASHBOARD_VARIABLES[name]
  unexplained = [
      (kind, path, old, new)
      for kind, path, old, new in _diff(source, GALLERY_VARIABLES[name])
      if not _variable_change_allowed(source, kind, path, old, new)
  ]
  assert unexplained == []


def test_gallery_dashboard_settings_match_the_dashboard():
  skip = {"panels", "templating", "__inputs", "__requires"}
  source = {k: v for k, v in DASHBOARD.items() if k not in skip}
  gallery = {k: v for k, v in GALLERY.items() if k not in skip}
  unexplained = []
  for kind, path, old, new in _diff(source, gallery):
    key = path[0]
    if len(path) == 1 and kind == "removed" and key in DASHBOARD_DEFAULTS:
      if _same(old, DASHBOARD_DEFAULTS[key]):
        continue
    if len(path) == 1 and kind == "added" and key in DASHBOARD_ADDITIONS:
      if _same(new, DASHBOARD_ADDITIONS[key]):
        continue
    if (
        path == ("schemaVersion",)
        and kind == "changed"
        and isinstance(new, int)
        and not isinstance(new, bool)
        and new >= old
    ):
      continue
    unexplained.append((kind, path, old, new))
  assert unexplained == []
  assert "id" not in GALLERY


def test_gallery_requires_the_tested_versions():
  requires = {item["id"]: item for item in GALLERY["__requires"]}
  assert len(GALLERY["__requires"]) == len(requires) == 2
  grafana = requires["grafana"]
  assert (grafana["type"], grafana["name"]) == ("grafana", "Grafana")
  assert _version(grafana["version"]) >= MIN_GRAFANA
  plugin = requires[BIGQUERY_PLUGIN]
  assert (plugin["type"], plugin["name"]) == ("datasource", "Google BigQuery")
  assert plugin["version"] == _plugin_pin()


def test_gallery_inputs_are_the_datasource_and_the_six_constants():
  # Whole entries, in order. The import screen shows each label, and a second
  # entry under the same name would otherwise go unnoticed.
  expected = [DATASOURCE_INPUT] + [
      {
          "name": f"VAR_{name.upper()}",
          "type": "constant",
          "label": DASHBOARD_VARIABLES[name]["label"],
          "value": value,
          "description": "",
      }
      for name, value in PLACEHOLDERS.items()
  ]
  assert list(_diff(expected, GALLERY["__inputs"])) == []


def test_gallery_constants_are_placeholder_variables():
  constants = {
      name: variable
      for name, variable in GALLERY_VARIABLES.items()
      if variable["type"] == "constant"
  }
  assert list(constants) == list(PLACEHOLDERS)
  for name, value in PLACEHOLDERS.items():
    ref = "${VAR_" + name.upper() + "}"
    variable = constants[name]
    assert variable["query"] == ref
    assert variable["current"]["text"] == variable["current"]["value"] == ref
    assert [(o["text"], o["value"]) for o in variable["options"]] == [
        (ref, ref)
    ]
    assert _same(variable["hide"], 2)
    assert variable["skipUrlSync"] is True
    # The dashboard holds the same placeholder, so no real value is exported.
    assert DASHBOARD_VARIABLES[name]["query"] == value


def test_gallery_datasource_input_binds_only_through_the_variable():
  (item,) = [i for i in GALLERY["__inputs"] if i["type"] == "datasource"]
  assert _same(item, DATASOURCE_INPUT)
  datasource = GALLERY_VARIABLES["datasource"]
  assert datasource["type"] == "datasource"
  assert datasource["query"] == BIGQUERY_PLUGIN
  assert _same(
      datasource["current"],
      {"selected": True, "text": "", "value": "${DS_BIGQUERY}"},
  )
  assert datasource.get("options", []) == []
  assert GALLERY_TEXT.count("${DS_BIGQUERY}") == 1


@pytest.mark.parametrize("name", QUERY_VARIABLES)
def test_gallery_query_variable_holds_no_saved_state(name):
  variable = GALLERY_VARIABLES[name]
  assert variable.get("current", {}) == {}
  assert variable.get("options", []) == []


@pytest.mark.parametrize(
    ("source", "gallery", "kind"),
    [(1, 1.0, "changed"), (True, 1, "changed"), (1, 1, None)],
)
def test_diff_compares_leaf_types(source, gallery, kind):
  expected = [] if kind is None else [(kind, ("value",), source, gallery)]
  assert list(_diff({"value": source}, {"value": gallery})) == expected


@pytest.mark.parametrize(
    ("ref", "uid"),
    [
        (None, None),
        ("${datasource}", None),
        ({}, None),
        ({"uid": "other"}, None),
        ({"uid": "${datasource}", "type": BIGQUERY_PLUGIN}, "${datasource}"),
    ],
    ids=["null", "string", "missing-uid", "unknown-uid", "valid"],
)
def test_datasource_refs_require_an_object_with_an_allowed_uid(ref, uid):
  refs = _datasource_refs({"panels": [{"datasource": ref}]})
  if uid is None:
    with pytest.raises(AssertionError):
      list(refs)
  else:
    assert list(refs) == [uid]


def test_gallery_keeps_every_runtime_datasource_reference():
  gallery = collections.Counter(_runtime_datasource_refs(GALLERY))
  assert gallery == collections.Counter(_runtime_datasource_refs(DASHBOARD))


@pytest.mark.parametrize(
    "dashboard", [DASHBOARD, GALLERY], ids=["source", "gallery"]
)
@pytest.mark.parametrize(
    "path",
    [
        pytest.param(("panels", 1), id="panel"),
        pytest.param(("panels", 1, "targets", 0), id="target"),
        pytest.param(("panels", 0, "panels", 0), id="nested-panel"),
        pytest.param(
            ("panels", 0, "panels", 0, "targets", 0), id="nested-target"
        ),
        pytest.param(("annotations", "list", 0), id="annotation"),
    ],
)
def test_runtime_datasource_refs_reject_missing_datasource(dashboard, path):
  dashboard = copy.deepcopy(dashboard)
  # Move a panel into the first row and collapse it.
  row = dashboard["panels"][0]
  row["collapsed"] = True
  row["panels"] = [dashboard["panels"].pop()]
  entry = dashboard
  for key in path:
    entry = entry[key]
  del entry["datasource"]
  with pytest.raises(AssertionError, match="missing datasource"):
    list(_runtime_datasource_refs(dashboard))


@pytest.mark.parametrize(
    "dashboard", [DASHBOARD, GALLERY], ids=["source", "gallery"]
)
def test_runtime_datasource_refs_reject_missing_agent_datasource(dashboard):
  dashboard = copy.deepcopy(dashboard)
  del _variables(dashboard)["agent"]["datasource"]
  with pytest.raises(
      AssertionError, match="missing datasource on query variable 'agent'"
  ):
    list(_runtime_datasource_refs(dashboard))


def test_runtime_datasource_refs_allow_text_panel_without_datasource():
  dashboard = {
      "panels": [{"id": 1, "type": "text"}],
      "templating": {"list": []},
  }
  assert list(_runtime_datasource_refs(dashboard)) == []


@pytest.mark.parametrize(
    "dashboard", [DASHBOARD, GALLERY], ids=["source", "gallery"]
)
@pytest.mark.parametrize(
    "uid, kind",
    [
        (uid, kind)
        for uid, expected in DATASOURCE_TYPES.items()
        # The types of the other uids are valid names, but wrong for this uid.
        for kind in (None, "wrong", 42, *DATASOURCE_TYPES.values())
        if kind != expected
    ],
)
def test_runtime_datasource_refs_reject_invalid_type(dashboard, kind, uid):
  dashboard = copy.deepcopy(dashboard)
  refs = [
      dashboard["panels"][1]["datasource"],
      dashboard["panels"][2]["datasource"],
      dashboard["annotations"]["list"][0]["datasource"],
  ]
  (ref,) = [ref for ref in refs if ref["uid"] == uid]
  if kind is None:
    del ref["type"]
  else:
    ref["type"] = kind
  with pytest.raises(AssertionError, match="invalid datasource type"):
    list(_runtime_datasource_refs(dashboard))


def test_gallery_holds_no_urls_credentials_or_hosts():
  for needle in (
      "private_key",
      "PRIVATE KEY",
      "client_email",
      "googleusercontent",
      "ya29.",
      "localhost",
  ):
    assert needle not in GALLERY_TEXT
  assert not re.search(r"https?://", GALLERY_TEXT)
  assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", GALLERY_TEXT)
  # Host names without a scheme, and IPv4 addresses, private ones included.
  assert HOST.findall(GALLERY_TEXT) == []
  assert IPV4.findall(GALLERY_TEXT) == []
