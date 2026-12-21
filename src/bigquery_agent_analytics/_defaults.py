# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Lightweight SDK defaults and helpers shared across optional features."""

import re
from typing import Optional

# gemini-2.5-flash was retired on Vertex AI on 2026-10-20.
DEFAULT_ENDPOINT = "gemini-3.8-flash"


_GEMINI_MAJOR_RE = re.compile(r"^gemini-(\d+)")


# Locations where BigQuery cannot route a short Gemini 3.x name itself
# and the global Vertex AI endpoint is required.
_GLOBAL_ENDPOINT_LOCATIONS = frozenset({"asia-south1"})


def resolve_ai_generate_endpoint(
    project: str, endpoint: str, location: Optional[str] = None
) -> str:
  """Expands a Gemini 3.x+ short model name to the global Vertex AI URL.

  BigQuery routes a short model name by query location (``US`` uses the
  ``us`` endpoint, ``EU`` the ``eu`` endpoint), which keeps data-processing
  location guarantees. The global endpoint is only used where the
  AI.GENERATE docs require it (``asia-south1``). Fully qualified endpoints,
  older models, custom names and every other location are returned
  unchanged.
  """
  if endpoint.startswith("https://"):
    return endpoint
  if (location or "").lower() not in _GLOBAL_ENDPOINT_LOCATIONS:
    return endpoint
  match = _GEMINI_MAJOR_RE.match(endpoint)
  if match and int(match.group(1)) >= 3:
    return (
        f"https://aiplatform.googleapis.com/v1/projects/{project}/"
        f"locations/global/publishers/google/models/{endpoint}"
    )
  return endpoint
