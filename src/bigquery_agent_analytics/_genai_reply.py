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

"""Config and reply checks for short direct Gemini API calls.

Shared by the memory service and the insights API fallbacks.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger("bigquery_agent_analytics." + __name__)

# Finish reasons that mean the model ended its reply normally.
_NORMAL_FINISH_REASONS = ("STOP", "FINISH_REASON_UNSPECIFIED")

# Gemini 1.x/2.x model IDs, bare or at the end of a path or URL. These
# models either don't think or take ``thinking_budget`` rather than
# ``thinking_level``, so they get no thinking config.
_PRE_GEMINI_3_MODEL = re.compile(r"(?:^|/)gemini-[12](?:[.-]|$)", re.IGNORECASE)


def generate_config(types, max_output_tokens: int, model: Optional[str] = None):
  """Config for a short helper call.

  No temperature is set, so the model's default temperature is kept on
  purpose. Thinking tokens count against ``max_output_tokens``, so a low
  thinking level leaves most of the cap for the answer. The thinking
  config is left out when ``model`` is a pre-3 Gemini model, which would
  reject ``thinking_level``, and on google-genai older than 1.51.0, which
  has no ``ThinkingLevel``.
  """
  thinking_level = getattr(getattr(types, "ThinkingLevel", None), "LOW", None)
  if thinking_level is None or (model and _PRE_GEMINI_3_MODEL.search(model)):
    return types.GenerateContentConfig(max_output_tokens=max_output_tokens)
  return types.GenerateContentConfig(
      max_output_tokens=max_output_tokens,
      thinking_config=types.ThinkingConfig(thinking_level=thinking_level),
  )


def reply_text(
    response,
    task: str,
    max_output_tokens: int,
    log: logging.Logger = logger,
) -> Optional[str]:
  """Returns the reply text, or None with a warning if it is unusable.

  Warnings go to ``log``, so callers can keep them under their own
  module's logger.

  A reply with no text at all is logged with its finish reason (or the
  prompt's block reason) instead of failing on ``None.strip()``. A reply
  that stopped for any reason other than a normal stop, for example
  ``MAX_TOKENS`` or ``SAFETY``, is returned with a warning that it may be
  incomplete.
  """
  finish_reason = None
  try:
    finish_reason = response.candidates[0].finish_reason
  except (AttributeError, IndexError, TypeError):
    pass
  text = (response.text or "").strip()
  if not text:
    # With no candidates at all, the prompt itself was usually blocked.
    block_reason = None
    if not getattr(response, "candidates", None):
      block_reason = getattr(
          getattr(response, "prompt_feedback", None), "block_reason", None
      )
    if isinstance(block_reason, str) and not str(block_reason).endswith(
        "BLOCKED_REASON_UNSPECIFIED"
    ):
      log.warning(
          "%s: the prompt was blocked (block_reason=%s).",
          task,
          block_reason,
      )
      return None
    log.warning(
        "%s: the model returned no text (finish_reason=%s).",
        task,
        finish_reason,
    )
    return None
  # google-genai finish reasons are str enums; anything else is unknown.
  reason = str(finish_reason) if isinstance(finish_reason, str) else ""
  if reason.endswith("MAX_TOKENS"):
    log.warning(
        "%s: the reply hit max_output_tokens=%d and may be cut off.",
        task,
        max_output_tokens,
    )
  elif reason and not reason.endswith(_NORMAL_FINISH_REASONS):
    log.warning(
        "%s: the reply stopped early (finish_reason=%s) and may be"
        " incomplete.",
        task,
        finish_reason,
    )
  return text
