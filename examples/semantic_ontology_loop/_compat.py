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

"""Load modules of the sibling examples without leaving a trace.

The siblings import each other by bare name (``import contracts``) from a
directory the caller puts on ``sys.path``, so a plain import would collide with
any other module called ``contracts``, ``lookup`` or ``adapter``. Here each
sibling keeps its modules in a private table. The bare names exist in
``sys.modules`` only while a module loads, and ``sys.path`` and whatever held
those names before are put back afterwards.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

EXAMPLES_DIR = Path(__file__).resolve().parents[1]

_LOADED: dict[str, dict[str, ModuleType]] = {}


def load_sibling(example: str, name: str) -> ModuleType:
  """Return ``examples/<example>/<name>.py`` as a private module.

  Modules of one example share their imports, so an exception class from
  ``contracts`` is the one ``publication`` raises. ``run`` is refused: a
  sibling's CLI is not a library, and ``run`` is the name the siblings share.
  """
  folder = EXAMPLES_DIR / example
  names = {p.stem for p in folder.glob("*.py")} - {"__init__", "run"}
  if name not in names:
    raise ImportError(f"no loadable module {name!r} in examples/{example}")
  loaded = _LOADED.setdefault(example, {})
  if name in loaded:
    return loaded[name]

  path_before = list(sys.path)
  modules_before = {n: sys.modules.pop(n) for n in names if n in sys.modules}
  sys.modules.update(loaded)
  sys.path.insert(0, str(folder))
  try:
    spec = importlib.util.spec_from_file_location(name, folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    loaded.update({n: sys.modules[n] for n in names if n in sys.modules})
  finally:
    for n in names:
      sys.modules.pop(n, None)
    sys.modules.update(modules_before)
    sys.path[:] = path_before
  return module
