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

"""Generate the PBIR report definition for the BQAA Power BI dashboard.

Produces all files under ``BQAA_Agent_Analytics.Report/definition/`` and
the theme ``StaticResources/RegisteredResources/BQAA.json`` from the Looker
Studio contracts and the ``report_visuals.yaml`` spec.
"""

import copy
import json
import math
import os
import os.path
import re

import yaml

# The pbip_common module is loaded via importlib by the test suite; for
# standalone use we fall back to a direct import.
try:
  from dashboards.power_bi.tools import pbip_common  # noqa: F401
except ImportError:
  pass

# When loaded via importlib.util.spec_from_file_location, pbip_common
# is not on sys.modules under its dotted name.  The test suite passes
# it explicitly.  We use a late-binding pattern: functions access
# pbip_common through a module reference that can be swapped.

# Schema URL constants (spec §5.8)
_VC_SCHEMA = (
    "https://developer.microsoft.com/json-schemas/fabric/item/report/"
    "definition/visualContainer/2.13.0/schema.json"
)
_VC_SCHEMA_V20 = (
    "https://developer.microsoft.com/json-schemas/fabric/item/report/"
    "definition/visualContainer/2.0.0/schema.json"
)
_PAGE_SCHEMA = (
    "https://developer.microsoft.com/json-schemas/fabric/item/report/"
    "definition/page/2.1.0/schema.json"
)
_PAGES_SCHEMA = (
    "https://developer.microsoft.com/json-schemas/fabric/item/report/"
    "definition/pagesMetadata/1.0.0/schema.json"
)
_REPORT_SCHEMA = (
    "https://developer.microsoft.com/json-schemas/fabric/item/report/"
    "definition/report/3.3.0/schema.json"
)
_VERSION_SCHEMA = (
    "https://developer.microsoft.com/json-schemas/fabric/item/report/"
    "definition/versionMetadata/1.0.0/schema.json"
)

_REPORT_DIR = "BQAA_Agent_Analytics.Report"
_DEF_DIR = os.path.join(_REPORT_DIR, "definition")
_PAGES_DIR = os.path.join(_DEF_DIR, "pages")
_THEME_DIR = os.path.join(_REPORT_DIR, "StaticResources", "RegisteredResources")
_BQCA_REPORT_DIR = "BQAA_BQCA_Analytics.Report"
# The theme's RegisteredResources item name.  report.json references the theme
# by this name in both themeCollection and resourcePackages.
_THEME_RESOURCE_NAME = "BQAA.json"

# Formatting applied on top of the Looker Studio parity layout (README D5,
# D16).  Object and property names follow the Power BI report theme schema
# (microsoft/powerbi-desktop-samples, reportThemeSchema-2.159.json).
_TITLE_FONT_COLOR = "#202124"  # theme foreground
_TITLE_FONT_SIZE = "12D"
# Per-card value formats selectable with `value_format` in report_visuals.yaml.
_CARD_VALUE_FORMATS = {
    # Exact numbers (4,512) instead of Power BI's automatic units (4.5K).
    "exact": {"labelDisplayUnits": "1D", "labelPrecision": "0L"},
}
# cardVisual layout.orientation: 0 = Grid, 1 = Vertical, 2 = Horizontal.
_CARD_ORIENTATION_VERTICAL = "1D"
# Every actionButton follows the template and render contract of Microsoft's
# Power BI report authoring references (microsoft/skills-for-fabric,
# powerbi-authoring, references/authoring/button.md): a 44 px tall button
# for an 11 pt label (the contract range is 40-56 px; a shorter button clips
# its label).
_BUTTON_HEIGHT = 44
_BUTTON_FONT_SIZE = "11D"


def _lit(value):
  """Wrap an already-encoded PBIR literal ("true", "'text'", "12D", "0L")."""
  return {"expr": {"Literal": {"Value": value}}}


def _str_lit(text):
  """Build a single-quoted PBIR string literal, escaping ' as ''."""
  escaped = str(text).replace("'", "''")
  return _lit(f"'{escaped}'")


def _solid_color(color):
  """Build a colour property value: PBIR nests colours under solid.color."""
  return {"solid": {"color": _str_lit(color)}}


def _slug(page_name):
  """Return the folder slug for a page (same as page name)."""
  return page_name


def _col_expr(entity, prop):
  """Build a Column query expression."""
  return {
      "Column": {
          "Expression": {"SourceRef": {"Entity": entity}},
          "Property": prop,
      }
  }


def _measure_expr(entity, prop):
  """Build a Measure query expression."""
  return {
      "Measure": {
          "Expression": {"SourceRef": {"Entity": entity}},
          "Property": prop,
      }
  }


def _projection(entity, prop, kind="Column", display_name=None):
  """Build a RoleProjection for a column or measure."""
  if kind == "Measure":
    field = _measure_expr(entity, prop)
    qref = f"{entity}.{prop}"
  else:
    field = _col_expr(entity, prop)
    qref = f"{entity}.{prop}"
  proj = {
      "field": field,
      "queryRef": qref,
      "nativeQueryRef": prop,
  }
  if display_name is not None:
    proj["displayName"] = display_name
  return proj


def _title_objects(title_text, show=True):
  """Build the title formatting objects for a visual.

  A visible title is drawn in the theme foreground, 12pt bold (README D16):
  Power BI's default light grey title was hard to read.
  """
  escaped = title_text.replace("'", "''")
  properties = {
      "show": {"expr": {"Literal": {"Value": "true" if show else "false"}}},
      "text": {"expr": {"Literal": {"Value": f"'{escaped}'"}}},
  }
  if show:
    properties["fontColor"] = _solid_color(_TITLE_FONT_COLOR)
    properties["fontSize"] = _lit(_TITLE_FONT_SIZE)
    properties["bold"] = _lit("true")
  return {"title": [{"properties": properties}]}


def _annotations(chart_id, is_parity=True, profile="adk"):
  """Build visual annotations for chart id and profile/oracle metadata."""
  anns = [{"name": "bqaa.chart_id", "value": chart_id}]
  if profile == "bqca":
    anns.append({"name": "bqaa.profile", "value": "bqca"})
  elif is_parity:
    anns.append(
        {
            "name": "bqaa.oracle_query",
            "value": f"oracle/queries/{chart_id}.sql",
        }
    )
  return anns


def _build_card_visual(vdef, model_spec, entity="events_v1"):
  """Build a cardVisual visual.json dict.

  The first measure is the headline value and carries the chart title as its
  display name; any further measure (the period-over-period change) is labelled
  "vs previous period", and a card with a change callout stacks its callouts
  vertically so neither label truncates (README D5).  `value_format` selects a
  number format for a single-value card (README D16).

  cardVisual formatting objects take only `{"id": ...}` selectors, and their
  settings apply to every callout of the card.  A blank value therefore keeps
  Power BI's own blank representation: a custom blank text would also relabel
  a blank headline (Total Tokens has no zero default).
  """
  measures = vdef.get("measures", [])
  title = vdef.get("title")
  data_role = {
      "projections": [
          _projection(
              entity,
              m,
              kind="Measure",
              display_name=title if i == 0 else "vs previous period",
          )
          for i, m in enumerate(measures)
      ]
  }
  objects = {}
  value_format = vdef.get("value_format")
  if value_format is not None:
    if value_format not in _CARD_VALUE_FORMATS:
      raise ValueError(
          f"{vdef.get('id')}: unknown value_format {value_format!r}; "
          f"expected one of {sorted(_CARD_VALUE_FORMATS)}"
      )
    if len(measures) > 1:
      raise ValueError(
          f"{vdef.get('id')}: value_format would format every callout; "
          "use it on single-value cards only"
      )
    objects["value"] = [
        {
            "properties": {
                prop: _lit(value)
                for prop, value in _CARD_VALUE_FORMATS[value_format].items()
            },
            "selector": {"id": "default"},
        }
    ]
  if len(measures) > 1:
    objects["layout"] = [
        {
            "properties": {"orientation": _lit(_CARD_ORIENTATION_VERTICAL)},
            "selector": {"id": "default"},
        }
    ]
  visual = {
      "visualType": "cardVisual",
      "query": {"queryState": {"Data": data_role}},
  }
  if objects:
    visual["objects"] = objects
  visual["visualContainerObjects"] = _title_objects(vdef["title"], show=False)
  return visual


def _build_bar_visual(vdef, model_spec, entity="events_v1"):
  """Build a clusteredBarChart visual.json dict."""
  cat_field = vdef.get("category", "")
  parts = cat_field.split(".")
  cat_entity = parts[0] if len(parts) > 1 else entity
  cat_prop = parts[-1]

  cat_proj = _projection(cat_entity, cat_prop, kind="Column")
  measure_proj = _projection(entity, vdef["measures"][0], kind="Measure")

  visual = {
      "visualType": "clusteredBarChart",
      "query": {
          "queryState": {
              "Category": {"projections": [cat_proj]},
              "Y": {"projections": [measure_proj]},
          },
          "sortDefinition": {
              "sort": [
                  {
                      "field": _measure_expr(entity, vdef["measures"][0]),
                      "direction": "Descending",
                  }
              ],
              "isDefaultSort": False,
          },
      },
      # Data labels: read each bar's value without hovering (README D16).
      "objects": {"labels": [{"properties": {"show": _lit("true")}}]},
      "visualContainerObjects": _title_objects(vdef["title"]),
  }
  return visual


def _build_column_visual(vdef, model_spec, entity="events_v1"):
  """Build a clusteredColumnChart over an axis with one or more measures."""
  del model_spec
  axis_field = vdef.get("axis", "Date.Date")
  parts = axis_field.split(".")
  axis_entity = parts[0] if len(parts) > 1 else entity
  axis_prop = parts[-1]

  axis_proj = _projection(axis_entity, axis_prop, kind="Column")
  measure_projs = [
      _projection(entity, m, kind="Measure") for m in vdef["measures"]
  ]
  objects = {}
  if len(measure_projs) > 1:
    objects["legend"] = [{"properties": {"show": _lit("true")}}]
  visual = {
      "visualType": "clusteredColumnChart",
      "query": {
          "queryState": {
              "Category": {"projections": [axis_proj]},
              "Y": {"projections": measure_projs},
          },
          "sortDefinition": {
              "sort": [
                  {
                      "field": _col_expr(axis_entity, axis_prop),
                      "direction": "Ascending",
                  }
              ],
              "isDefaultSort": False,
          },
      },
      "visualContainerObjects": _title_objects(vdef["title"]),
  }
  if objects:
    visual["objects"] = objects
  return visual


def _build_donut_visual(vdef, model_spec, entity="events_v1"):
  """Build a donutChart visual.json dict."""
  del model_spec
  cat_field = vdef.get("category", "")
  parts = cat_field.split(".")
  cat_entity = parts[0] if len(parts) > 1 else entity
  cat_prop = parts[-1]

  cat_proj = _projection(cat_entity, cat_prop, kind="Column")
  measure_proj = _projection(entity, vdef["measures"][0], kind="Measure")

  return {
      "visualType": "donutChart",
      "query": {
          "queryState": {
              "Category": {"projections": [cat_proj]},
              "Y": {"projections": [measure_proj]},
          },
          "sortDefinition": {
              "sort": [
                  {
                      "field": _measure_expr(entity, vdef["measures"][0]),
                      "direction": "Descending",
                  }
              ],
              "isDefaultSort": False,
          },
      },
      "objects": {
          "legend": [{"properties": {"show": _lit("true")}}],
          "labels": [{"properties": {"show": _lit("true")}}],
      },
      "visualContainerObjects": _title_objects(vdef["title"]),
  }


def _build_time_series_visual(vdef, visual_type, entity="events_v1"):
  """Build an areaChart or lineChart over Date.Date (optionally by series)."""
  axis_field = vdef.get("axis", "Date.Date")
  parts = axis_field.split(".")
  axis_entity = parts[0]
  axis_prop = parts[1]

  axis_proj = _projection(axis_entity, axis_prop, kind="Column")
  measure_projs = [
      _projection(entity, m, kind="Measure") for m in vdef["measures"]
  ]

  query_state = {
      "Category": {"projections": [axis_proj]},
      "Y": {"projections": measure_projs},
  }

  # Series (pivot): one area or line per series value, not a stack
  series_field = vdef.get("series")
  if series_field:
    sparts = series_field.split(".")
    s_entity = sparts[0]
    s_prop = sparts[1]
    series_proj = _projection(s_entity, s_prop, kind="Column")
    query_state["Series"] = {"projections": [series_proj]}

  visual = {
      "visualType": visual_type,
      "query": {"queryState": query_state},
  }
  if visual_type == "areaChart":
    # An area's fill encodes magnitude, so its value axis starts at zero
    # (README D16); Power BI otherwise auto-scales it, exaggerating changes.
    visual["objects"] = {"valueAxis": [{"properties": {"start": _lit("0D")}}]}
  visual["visualContainerObjects"] = _title_objects(vdef["title"])
  return visual


def _build_area_visual(vdef, model_spec, entity="events_v1"):
  """Build an areaChart visual.json dict."""
  del model_spec
  return _build_time_series_visual(vdef, "areaChart", entity=entity)


def _build_line_visual(vdef, model_spec, entity="events_v1"):
  """Build a lineChart visual.json dict (README D15)."""
  del model_spec
  return _build_time_series_visual(vdef, "lineChart", entity=entity)


def _build_slicer_visual(slicer_def):
  """Build a slicer visual.json dict."""
  field = slicer_def["field"]
  parts = field.split(".")
  entity = parts[0]
  prop = parts[1]

  proj = _projection(entity, prop, kind="Column")
  mode = slicer_def.get("mode", "Dropdown")

  objects = {
      "data": [
          {
              "properties": {
                  "mode": {"expr": {"Literal": {"Value": f"'{mode}'"}}}
              }
          }
      ],
      "header": [
          {
              "properties": {
                  "show": {"expr": {"Literal": {"Value": "true"}}},
                  "text": {
                      "expr": {
                          "Literal": {
                              "Value": f"'{slicer_def['display_name']}'"
                          }
                      }
                  },
              }
          }
      ],
  }
  if mode == "Dropdown":
    # A search box: Trace ID and Span ID list thousands of hex values
    # (README D17).
    objects["general"] = [{"properties": {"selfFilterEnabled": _lit("true")}}]

  visual = {
      "visualType": "slicer",
      "query": {"queryState": {"Values": {"projections": [proj]}}},
      "objects": objects,
      "syncGroup": {
          "groupName": slicer_def["sync_group"],
          "fieldChanges": True,
          "filterChanges": True,
      },
  }
  return visual


def _build_textbox_visual(ndef):
  """Build a textbox visual.json dict."""
  content = ndef.get("content", {})
  ctype = content.get("type", "p")
  text = content.get("text", "")
  align = content.get("align", "center")
  escaped = text.replace("'", "''")

  if ctype == "spacer":
    paragraphs = [{"textRuns": [{"value": ""}]}]
  elif ctype in ("h1", "h2"):
    font_size = "24pt" if ctype == "h1" else "18pt"
    font_weight = "bold"
    runs = [
        {
            "value": text,
            "textStyle": {
                "fontSize": font_size,
                "fontWeight": font_weight,
            },
        }
    ]
    para = {"textRuns": runs}
    if align:
      para["horizontalAlignment"] = align.capitalize()
    paragraphs = [para]
    para_text = content.get("paragraph")
    if para_text:
      paragraphs.append(
          {
              "textRuns": [{"value": para_text}],
              "horizontalAlignment": align.capitalize() if align else None,
          }
      )
      # Remove None values
      paragraphs[-1] = {
          k: v for k, v in paragraphs[-1].items() if v is not None
      }
  else:
    paragraphs = [{"textRuns": [{"value": text}]}]

  return {
      "visualType": "textbox",
      "objects": {"general": [{"properties": {"paragraphs": paragraphs}}]},
  }


def _dual_entry(show, styling):
  """Build an actionButton formatting object: `show`, then the styling.

  Power BI reads a button object as two entries: one without a selector that
  holds only `show` (all states), and one with the `{"id": "default"}` state
  selector that holds the styling.  A single entry that carries both, with or
  without a selector, is ignored, and the button renders with its defaults.
  """
  return [
      {"properties": {"show": _lit(show)}},
      {"properties": styling, "selector": {"id": "default"}},
  ]


def _action_button(text, link, fill_color, font_color, outline_color=None):
  """Build an actionButton visual.json dict.

  `link` holds the visualLink properties besides `show` (the action).  The
  objects follow Microsoft's actionButton template and render contract (see
  _BUTTON_HEIGHT): dual-entry text, icon, fill and outline; a rounded
  rectangle drawn edge to edge; and no container background or border, which
  would otherwise draw a white box around an inset fill.  The icon stays
  hidden, but its slot is placed left of the label, as the default slot above
  the label pushes the text down.
  """
  if outline_color:
    outline = _dual_entry("true", {"lineColor": _solid_color(outline_color)})
  else:
    # A hidden outline has nothing to style: one entry without a selector.
    outline = [{"properties": {"show": _lit("false")}}]
  return {
      "visualType": "actionButton",
      "objects": {
          "text": _dual_entry(
              "true",
              {
                  "text": _str_lit(text),
                  "fontSize": _lit(_BUTTON_FONT_SIZE),
                  "fontColor": _solid_color(font_color),
                  "bold": _lit("true"),
                  "horizontalAlignment": _str_lit("center"),
              },
          ),
          "icon": _dual_entry(
              "false",
              {"shapeType": _str_lit("blank"), "placement": _str_lit("left")},
          ),
          "fill": _dual_entry(
              "true",
              {
                  "fillColor": _solid_color(fill_color),
                  "transparency": _lit("0D"),
              },
          ),
          "outline": outline,
          # The geometry lives in the entry without a selector; Power BI draws
          # the shape named by the {"id": "default"} entry.
          "shape": [
              {
                  "properties": {
                      "tileShape": _str_lit("rectangleRounded"),
                      "roundEdge": _lit("8L"),
                  }
              },
              {
                  "properties": {"tileShape": _str_lit("rectangleRounded")},
                  "selector": {"id": "default"},
              },
          ],
      },
      "visualContainerObjects": {
          "background": [{"properties": {"show": _lit("false")}}],
          "border": [{"properties": {"show": _lit("false")}}],
          "visualLink": [{"properties": {"show": _lit("true"), **link}}],
      },
      "drillFilterOtherVisuals": True,
  }


def _button_rect(cell):
  """Return a _BUTTON_HEIGHT tall rect centred vertically in a grid cell."""
  rect = dict(cell)
  rect["y"] = cell["y"] + (cell["height"] - _BUTTON_HEIGHT) // 2
  rect["height"] = _BUTTON_HEIGHT
  return rect


def _build_button_visual(ndef):
  """Build a page-navigation actionButton (white text on the fill colour)."""
  return _action_button(
      ndef.get("button_text", ""),
      {
          "type": _str_lit("PageNavigation"),
          "navigationSection": _str_lit(ndef.get("target_page", "")),
      },
      fill_color=ndef.get("fill_color", "#E52592"),
      font_color="#FFFFFF",
  )


def _build_header_button(bdef, action):
  """Build a header actionButton: Reset filters or drill-through Back."""
  link = {"type": _str_lit(action)}
  if bdef.get("tooltip"):
    link["tooltip"] = _str_lit(bdef["tooltip"])
  return _action_button(
      bdef["button_text"],
      link,
      fill_color=bdef["fill_color"],
      font_color=bdef["font_color"],
      outline_color=bdef.get("outline_color"),
  )


def _build_table_visual(ti_def, entity="events_v1"):
  """Build a tableEx visual from columns and optional measures."""
  cols = ti_def.get("columns", [])
  projections = []
  for col_path in cols:
    parts = col_path.split(".")
    col_entity = parts[0] if len(parts) > 1 else entity
    prop = parts[-1]
    projections.append(_projection(col_entity, prop, kind="Column"))

  for mname in ti_def.get("measures", []):
    projections.append(_projection(entity, mname, kind="Measure"))

  sort_def = None
  if ti_def.get("sort"):
    s = ti_def["sort"]
    if "measure" in s:
      sort_field = _measure_expr(entity, s["measure"])
    else:
      sparts = s["field"].split(".")
      s_entity = sparts[0] if len(sparts) > 1 else entity
      s_prop = sparts[-1]
      sort_field = _col_expr(s_entity, s_prop)
    sort_def = {
        "sort": [
            {
                "field": sort_field,
                "direction": s["direction"],
            }
        ],
        "isDefaultSort": False,
    }

  visual = {
      "visualType": "tableEx",
      "query": {"queryState": {"Values": {"projections": projections}}},
  }
  if sort_def:
    visual["query"]["sortDefinition"] = sort_def
  if ti_def.get("title"):
    visual["visualContainerObjects"] = _title_objects(ti_def["title"])
  return visual


def _build_visual_container(name, rect, z, tab_order, visual, annotations=None):
  """Wrap a visual definition in a visual container."""
  vc = {
      "$schema": _VC_SCHEMA,
      "name": name,
      "position": {
          "x": rect["x"],
          "y": rect["y"],
          "z": z,
          "height": rect["height"],
          "width": rect["width"],
          "tabOrder": tab_order,
      },
      "visual": visual,
  }
  if annotations:
    vc["annotations"] = annotations
  if visual.get("visualType") == "actionButton":
    # As Power BI Desktop records an inserted button (button template).
    vc["howCreated"] = "InsertVisualButton"
  return vc


def _build_page_heading(page_display_name):
  """Build the page-heading textbox visual."""
  escaped = page_display_name.replace("'", "''")
  visual = {
      "visualType": "textbox",
      "objects": {
          "general": [
              {
                  "properties": {
                      "paragraphs": [
                          {
                              "textRuns": [
                                  {
                                      "value": page_display_name,
                                      "textStyle": {
                                          "fontSize": "18pt",
                                          "fontWeight": "bold",
                                      },
                                  }
                              ]
                          }
                      ]
                  }
              }
          ]
      },
  }
  return visual


def _build_report_filter(filter_def):
  """Build a report-level filter from the spec."""
  field = filter_def["field"]
  parts = field.split(".")
  entity = parts[0]
  prop = parts[1]

  result = {
      "name": filter_def["name"],
      "field": _col_expr(entity, prop),
      "type": filter_def["type"],
      "howCreated": "User",
  }

  if filter_def.get("hidden"):
    result["isHiddenInViewMode"] = True
  if filter_def.get("locked"):
    result["isLockedInViewMode"] = True

  if filter_def.get("values"):
    result["filter"] = {
        "Version": 2,
        "From": [{"Name": "a", "Entity": entity, "Type": 0}],
        "Where": [
            {
                "Condition": {
                    "In": {
                        "Expressions": [_col_expr_from_source("a", prop)],
                        "Values": [
                            [{"Literal": {"Value": f"'{v}'"}}]
                            for v in filter_def["values"]
                        ],
                    }
                }
            }
        ],
    }

  return result


def _col_expr_from_source(source, prop):
  """Build a Column expression referencing a From-source alias."""
  return {
      "Column": {
          "Expression": {"SourceRef": {"Source": source}},
          "Property": prop,
      }
  }


def _theme_json(spec):
  """Build the theme JSON dict."""
  t = spec["theme"]
  theme = {
      "name": t["name"],
      "dataColors": list(t["data_colors"]),
      "foreground": t["foreground"],
      "foregroundNeutralSecondary": t["foreground_neutral_secondary"],
      "background": t["background"],
      "backgroundLight": t["background_light"],
      "tableAccent": t["table_accent"],
      "bad": t["bad"],
  }
  return theme


def _theme_collection():
  """Build the themeCollection for report.json (spec §5.7).

  The customTheme name is the RegisteredResources item name ("BQAA.json"),
  as Power BI Desktop writes it; the theme does not resolve by its display
  name ("BQAA"), and the report then falls back to the default palette.
  """
  return {
      "customTheme": {
          "name": _THEME_RESOURCE_NAME,
          "reportVersionAtImport": {
              "visual": "2.13.0",
              "page": "2.1.0",
              "report": "3.3.0",
          },
          "type": "RegisteredResources",
      }
  }


def _resource_packages():
  """Build the resourcePackages for report.json (spec §5.7)."""
  return [
      {
          "name": "RegisteredResources",
          "type": "RegisteredResources",
          "items": [
              {
                  "name": _THEME_RESOURCE_NAME,
                  "path": _THEME_RESOURCE_NAME,
                  "type": "CustomTheme",
              }
          ],
      }
  ]


def _drillthrough_binding(dt_def):
  """Build the pageBinding and filterConfig of a drill-through page.

  Each drill-through field is a page filter created by drill-through, bound
  by name to a parameter of the page binding (PBIR page schema 2.1.0).
  Right-clicking a data point of that field on another page then offers
  Drill through -> this page, filtered to the point (README D12).
  """
  parameters = []
  filters = []
  for field in dt_def["fields"]:
    entity, prop = field.split(".")
    filter_name = "bqaa-drillthrough-" + prop.lower().replace("_", "-")
    parameters.append(
        {
            "name": f"{filter_name}-parameter",
            "boundFilter": filter_name,
            "fieldExpr": _col_expr(entity, prop),
        }
    )
    filters.append(
        {
            "name": filter_name,
            "field": _col_expr(entity, prop),
            "type": "Categorical",
            "howCreated": "Drillthrough",
        }
    )
  binding = {
      "name": dt_def["binding_name"],
      "type": "Drillthrough",
      "parameters": parameters,
  }
  if dt_def.get("accepts_filter_context"):
    binding["acceptsFilterContext"] = dt_def["accepts_filter_context"]
  return binding, {"filters": filters}


def _listener_matrix(visuals_spec, page_name=None):
  """Compute the visualInteractions NoFilter set (spec §5.4, F4).

  F4: User ID listener = 33/37. The 4 exceptions are:
  usage-top-5-users-with-most-tokens-consumption,
  usage-token-usage-split-by-agent,
  usage-top-5-users-with-most-traces,
  usage-traces-split-by-agent.

  These 4 charts do NOT listen to slicer-user-id, so each gets a
  NoFilter entry from slicer-user-id.  When *page_name* is given,
  only entries whose target visual is on that page are returned.
  """
  no_filter = []
  for vdef in visuals_spec["parity_visuals"]:
    if not vdef.get("listens_user_id", True):
      if page_name is not None and vdef["page"] != page_name:
        continue
      no_filter.append(
          {
              "source": "slicer-user-id",
              "target": vdef["id"],
              "type": "NoFilter",
          }
      )
  return no_filter


def _collect_visuals_for_page(
    page_name,
    visuals_spec,
    model_spec,
    common,
    *,
    entity="events_v1",
    header_rects=None,
    profile="adk",
):
  """Collect all visual containers for a page, sorted by z/tabOrder."""
  rects_map = header_rects if header_rects is not None else common.HEADER_RECTS
  visuals = []

  # Page heading
  heading_rect = rects_map["page-heading"]
  heading_visual = _build_page_heading(
      _page_display_name(page_name, visuals_spec)
  )
  visuals.append(
      _build_visual_container(
          "page-heading",
          heading_rect,
          1000,
          1000,
          heading_visual,
      )
  )

  # Slicers (5 per page)
  for i, sdef in enumerate(visuals_spec["slicers"]):
    sname = sdef["name"]
    srect = rects_map[sname]
    svisual = _build_slicer_visual(sdef)
    visuals.append(
        _build_visual_container(sname, srect, 2000 + i, 2000 + i, svisual)
    )

  # Header button: Reset filters on every report page (README D17).  The
  # hidden drill-through page has Back instead (README D12): Clear all
  # slicers does not clear drill-through filters, so a Reset button there
  # could not bring back the other members.
  drill = visuals_spec.get("drillthrough")
  if drill and drill["page"] == page_name:
    back = drill["back_button"]
    header_buttons = [(back["name"], _build_header_button(back, "Back"))]
  else:
    reset = visuals_spec.get("header_controls", {}).get("reset_filters")
    header_buttons = []
    if reset:
      header_buttons.append(
          (reset["name"], _build_header_button(reset, "ClearAllSlicers"))
      )
  for i, (bname, bvisual) in enumerate(header_buttons):
    visuals.append(
        _build_visual_container(
            bname, rects_map[bname], 2100 + i, 2100 + i, bvisual
        )
    )

  # Body visuals: parity charts, non-data, trace/drill-through inspector
  body_visuals = []
  idx = 0

  # Parity visuals on this page
  for vdef in visuals_spec["parity_visuals"]:
    if vdef["page"] != page_name:
      continue
    rect = common.canvas_rect(vdef["geometry"])
    vtype = vdef["visual_type"]
    if vtype == "cardVisual":
      visual = _build_card_visual(vdef, model_spec, entity=entity)
    elif vtype == "clusteredBarChart":
      visual = _build_bar_visual(vdef, model_spec, entity=entity)
    elif vtype == "clusteredColumnChart":
      visual = _build_column_visual(vdef, model_spec, entity=entity)
    elif vtype == "donutChart":
      visual = _build_donut_visual(vdef, model_spec, entity=entity)
    elif vtype == "areaChart":
      visual = _build_area_visual(vdef, model_spec, entity=entity)
    elif vtype == "lineChart":
      visual = _build_line_visual(vdef, model_spec, entity=entity)
    elif vtype == "tableEx":
      visual = _build_table_visual(vdef, entity=entity)
    else:
      raise ValueError(f"{vdef['id']}: unsupported visual_type {vtype!r}")
    annotations = _annotations(vdef["id"], profile=profile)
    vc = _build_visual_container(
        vdef["id"],
        rect,
        3000 + idx,
        3000 + idx,
        visual,
        annotations=annotations,
    )
    body_visuals.append((vdef["geometry"], vc))
    idx += 1

  # Non-data elements on this page
  for ndef in visuals_spec.get("non_data_elements", []):
    if ndef["page"] != page_name:
      continue
    rect = common.canvas_rect(ndef["geometry"])
    vt = ndef["visual_type"]
    if vt == "textbox":
      visual = _build_textbox_visual(ndef)
    elif vt == "actionButton":
      visual = _build_button_visual(ndef)
      # The manifest cells are 32 and 72 px tall; the button render contract
      # needs 40-56 px, so the button is centred in its cell.
      rect = _button_rect(rect)
    else:
      continue
    vc = _build_visual_container(
        ndef["id"],
        rect,
        3000 + idx,
        3000 + idx,
        visual,
        annotations=_annotations(ndef["id"], is_parity=False, profile=profile),
    )
    body_visuals.append((ndef["geometry"], vc))
    idx += 1

  # Trace Inspector table (ADK), repeated on the drill-through page
  ti = visuals_spec.get("trace_inspector")
  if _shows_trace_table(page_name, visuals_spec):
    rect = common.canvas_rect(ti["geometry"])
    visual = _build_table_visual(ti, entity=entity)
    vc = _build_visual_container(
        ti["name"],
        rect,
        3000 + idx,
        3000 + idx,
        visual,
        annotations=_annotations(ti["name"], is_parity=False, profile=profile),
    )
    body_visuals.append((ti["geometry"], vc))
    idx += 1

  # Drill-through inspector table (BQCA)
  if drill and drill["page"] == page_name and drill.get("inspector_table"):
    dt_tbl = drill["inspector_table"]
    rect = common.canvas_rect(dt_tbl["geometry"])
    visual = _build_table_visual(dt_tbl, entity=entity)
    vc = _build_visual_container(
        dt_tbl["name"],
        rect,
        3000 + idx,
        3000 + idx,
        visual,
        annotations=_annotations(
            dt_tbl["name"], is_parity=False, profile=profile
        ),
    )
    body_visuals.append((dt_tbl["geometry"], vc))
    idx += 1

  # Sort body visuals by (row, col) for z/tabOrder
  body_visuals.sort(key=lambda x: (x[0]["row"], x[0]["col"]))
  for i, (geom, vc) in enumerate(body_visuals):
    vc["position"]["z"] = 4000 + i
    vc["position"]["tabOrder"] = 4000 + i
    visuals.append(vc)

  return visuals


def _report_pages(visuals_spec):
  """Return the report pages in tab order.

  The 8 Looker Studio parity pages, then the drill-through page (README D12).
  The drill-through page is not a Looker Studio page: it is hidden in view
  mode and opened only by drill-through, so its drill-through filters never
  stay on a page that users open from the page tabs.
  """
  pages = list(visuals_spec["pages"])
  drill = visuals_spec.get("drillthrough")
  if drill:
    pages.append(
        {
            "name": drill["page"],
            "display_name": drill["display_name"],
            "height": drill["height"],
        }
    )
  return pages


def _shows_trace_table(page_name, visuals_spec):
  """Whether the Trace Inspector table is drawn on this page."""
  ti = visuals_spec.get("trace_inspector")
  if not ti:
    return False
  drill = visuals_spec.get("drillthrough")
  return ti["page"] == page_name or bool(drill and drill["page"] == page_name)


def _page_display_name(page_name, visuals_spec):
  """Get the display name for a page."""
  for p in _report_pages(visuals_spec):
    if p["name"] == page_name:
      return p["display_name"]
  return page_name


def _page_heights(visuals_spec, common, header_rects=None):
  """Compute page heights from body rects + spec override."""
  rects_map = header_rects if header_rects is not None else common.HEADER_RECTS
  heights = {}
  drill = visuals_spec.get("drillthrough")
  for p in _report_pages(visuals_spec):
    pname = p["name"]
    # Collect body rects for this page
    rects = []
    for vdef in visuals_spec["parity_visuals"]:
      if vdef["page"] == pname:
        rects.append(common.canvas_rect(vdef["geometry"]))
    for ndef in visuals_spec.get("non_data_elements", []):
      if ndef["page"] == pname:
        rects.append(common.canvas_rect(ndef["geometry"]))
    if _shows_trace_table(pname, visuals_spec):
      rects.append(
          common.canvas_rect(visuals_spec["trace_inspector"]["geometry"])
      )
    if drill and drill["page"] == pname and drill.get("inspector_table"):
      rects.append(common.canvas_rect(drill["inspector_table"]["geometry"]))
    # Include header rects
    for hr in rects_map.values():
      rects.append(hr)
    computed = common.page_height(rects)
    # Use the spec override if it's larger (spec heights are
    # the normative values from spec §5.1)
    spec_h = p.get("height", computed)
    heights[pname] = max(spec_h, computed)
  return heights


def build_report(contracts, visuals_spec, model_spec=None):
  """Build the full report definition.

  Args:
    contracts: Looker Studio contracts (from pbip_common.load_contracts).
    visuals_spec: The report_visuals.yaml dict (from
      pbip_common.load_spec("report_visuals")).
    model_spec: The semantic_model.yaml dict (from
      pbip_common.load_spec("semantic_model")). Optional; used for
      measure name validation.

  Returns:
    A dict mapping relative file paths to file content strings.
  """
  # Import pbip_common dynamically
  import importlib.util

  common_path = os.path.join(
      os.path.dirname(os.path.abspath(__file__)),
      "pbip_common.py",
  )
  _mod_spec = importlib.util.spec_from_file_location("pbip_common", common_path)
  common = importlib.util.module_from_spec(_mod_spec)
  _mod_spec.loader.exec_module(common)

  files = {}

  # version.json
  files[os.path.join(_DEF_DIR, "version.json")] = common.dump_json(
      {
          "$schema": _VERSION_SCHEMA,
          "version": "2.0.0",
      }
  )

  # report.json
  report_json = {
      "$schema": _REPORT_SCHEMA,
      "themeCollection": _theme_collection(),
      "resourcePackages": _resource_packages(),
      "filterConfig": {
          "filters": [
              _build_report_filter(f) for f in visuals_spec["report_filters"]
          ]
      },
  }
  files[os.path.join(_DEF_DIR, "report.json")] = common.dump_json(report_json)

  # pages.json
  pages = _report_pages(visuals_spec)
  page_order = [p["name"] for p in pages]
  pages_json = {
      "$schema": _PAGES_SCHEMA,
      "pageOrder": page_order,
      "activePageName": "token-consumption",
  }
  files[os.path.join(_PAGES_DIR, "pages.json")] = common.dump_json(pages_json)

  # Per-page page.json and visual.json files
  page_heights = _page_heights(visuals_spec, common)
  drill = visuals_spec.get("drillthrough")

  for p in pages:
    pname = p["name"]
    pslug = _slug(pname)
    pdir = os.path.join(_PAGES_DIR, pslug)

    # page.json
    page_no_filter = _listener_matrix(visuals_spec, page_name=pname)
    page_json = {
        "$schema": _PAGE_SCHEMA,
        "name": pname,
        "displayName": p["display_name"],
        "displayOption": "FitToWidth",
        "height": page_heights[pname],
        "width": 1280,
    }
    if "looker_page_id" in p:
      page_json["annotations"] = [
          {
              "name": "bqaa.looker_page_id",
              "value": p["looker_page_id"],
          }
      ]
    if page_no_filter:
      page_json["visualInteractions"] = page_no_filter
    if drill and drill["page"] == pname:
      page_json["visibility"] = "HiddenInViewMode"
      page_json["pageBinding"], page_json["filterConfig"] = (
          _drillthrough_binding(drill)
      )
    files[os.path.join(pdir, "page.json")] = common.dump_json(page_json)

    # Visuals
    visuals = _collect_visuals_for_page(pname, visuals_spec, model_spec, common)
    for vc in visuals:
      vname = vc["name"]
      vdir = os.path.join(pdir, "visuals", vname)
      files[os.path.join(vdir, "visual.json")] = common.dump_json(vc)

  # Theme JSON
  files[os.path.join(_THEME_DIR, _THEME_RESOURCE_NAME)] = common.dump_json(
      _theme_json(visuals_spec)
  )

  return files


def build_bqca_report(contracts, visuals_spec, model_spec=None):
  """Build the full PBIR report definition for the 7-page BQCA template.

  Args:
    contracts: Looker Studio BQCA contracts (from
      pbip_common.load_bqca_contracts).
    visuals_spec: The bqca_report_visuals.yaml dict.
    model_spec: Optional bqca_semantic_model.yaml dict for measure validation.

  Returns:
    A dict mapping relative file paths under BQAA_BQCA_Analytics.Report/ to
    serialized file content strings.
  """
  import importlib.util

  common_path = os.path.join(
      os.path.dirname(os.path.abspath(__file__)),
      "pbip_common.py",
  )
  _mod_spec = importlib.util.spec_from_file_location("pbip_common", common_path)
  common = importlib.util.module_from_spec(_mod_spec)
  _mod_spec.loader.exec_module(common)

  common.validate_bqca_contracts(contracts)

  if model_spec is not None:
    known_measures = {m["name"] for m in model_spec.get("measures", [])}
    for vdef in visuals_spec["parity_visuals"]:
      for mname in vdef.get("measures", []):
        if mname not in known_measures:
          raise ValueError(
              f"BQCA visual {vdef['id']!r} references unknown measure {mname!r}"
          )
      sort_cfg = vdef.get("sort") or {}
      if "measure" in sort_cfg and sort_cfg["measure"] not in known_measures:
        raise ValueError(
            f"BQCA visual {vdef['id']!r} sorts by unknown measure"
            f" {sort_cfg['measure']!r}"
        )

  def_dir = os.path.join(_BQCA_REPORT_DIR, "definition")
  pages_dir = os.path.join(def_dir, "pages")
  theme_dir = os.path.join(
      _BQCA_REPORT_DIR, "StaticResources", "RegisteredResources"
  )
  files = {}

  files[os.path.join(def_dir, "version.json")] = common.dump_json(
      {
          "$schema": _VERSION_SCHEMA,
          "version": "2.0.0",
      }
  )

  report_json = {
      "$schema": _REPORT_SCHEMA,
      "themeCollection": _theme_collection(),
      "resourcePackages": _resource_packages(),
      "filterConfig": {
          "filters": [
              _build_report_filter(f) for f in visuals_spec["report_filters"]
          ]
      },
  }
  files[os.path.join(def_dir, "report.json")] = common.dump_json(report_json)

  pages = _report_pages(visuals_spec)
  page_order = [p["name"] for p in pages]
  pages_json = {
      "$schema": _PAGES_SCHEMA,
      "pageOrder": page_order,
      "activePageName": "token-consumption",
  }
  files[os.path.join(pages_dir, "pages.json")] = common.dump_json(pages_json)

  page_heights = _page_heights(
      visuals_spec, common, header_rects=common.BQCA_HEADER_RECTS
  )
  drill = visuals_spec.get("drillthrough")
  visible_page_filter_specs = visuals_spec.get("visible_page_filters", [])

  for p in pages:
    pname = p["name"]
    pslug = _slug(pname)
    pdir = os.path.join(pages_dir, pslug)

    page_json = {
        "$schema": _PAGE_SCHEMA,
        "name": pname,
        "displayName": p["display_name"],
        "displayOption": "FitToWidth",
        "height": page_heights[pname],
        "width": 1280,
    }
    if "looker_page_id" in p:
      page_json["annotations"] = [
          {
              "name": "bqaa.looker_page_id",
              "value": p["looker_page_id"],
          }
      ]
    if drill and drill["page"] == pname:
      page_json["visibility"] = "HiddenInViewMode"
      page_json["pageBinding"], page_json["filterConfig"] = (
          _drillthrough_binding(drill)
      )
      no_filter_sources = drill.get("no_filter_sources") or []
      if no_filter_sources:
        target_name = drill["inspector_table"]["name"]
        page_json["visualInteractions"] = [
            {
                "source": src,
                "target": target_name,
                "type": "NoFilter",
            }
            for src in no_filter_sources
        ]
    elif visible_page_filter_specs:
      page_json["filterConfig"] = {
          "filters": [
              _build_report_filter({**f, "name": f"{f['name']}-{pslug}"})
              for f in visible_page_filter_specs
          ]
      }
    files[os.path.join(pdir, "page.json")] = common.dump_json(page_json)

    visuals = _collect_visuals_for_page(
        pname,
        visuals_spec,
        model_spec,
        common,
        entity="bqca_events_v1",
        header_rects=common.BQCA_HEADER_RECTS,
        profile="bqca",
    )
    for vc in visuals:
      vname = vc["name"]
      vdir = os.path.join(pdir, "visuals", vname)
      files[os.path.join(vdir, "visual.json")] = common.dump_json(vc)

  files[os.path.join(theme_dir, _THEME_RESOURCE_NAME)] = common.dump_json(
      _theme_json(visuals_spec)
  )

  return files
