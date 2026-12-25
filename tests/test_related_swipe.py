"""移动端「同类推荐」横滑手势回归探针的 pytest 包装器。

运行：python -m pytest tests/test_related_swipe.py -q
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_related_swipe_probes():
    result = subprocess.run(
        ["node", "tests/test_related_swipe.mjs"],
        cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    assert result.returncode == 0, (result.stdout or "") + (result.stderr or "")
