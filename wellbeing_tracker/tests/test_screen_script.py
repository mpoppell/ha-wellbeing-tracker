"""The screen's script: a function defined twice silently replaces the first (the empty Meds rows on Check-in, 0.37.0)."""

import re
from collections import Counter
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "app" / "static" / "app.js"


def test_no_function_is_defined_twice():
    names = re.findall(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", SCRIPT.read_text(), flags=re.M)
    twice = sorted(n for n, c in Counter(names).items() if c > 1)
    assert not twice, f"Defined more than once: {', '.join(twice)}"
