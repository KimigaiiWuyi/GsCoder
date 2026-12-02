import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_PLUGIN_OUTER = _TESTS.parent
_REPO_ROOT = _PLUGIN_OUTER.parents[2]

for _path in (str(_REPO_ROOT), str(_PLUGIN_OUTER), str(_TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)
