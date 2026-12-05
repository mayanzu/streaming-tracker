"""pytest 会话级数据库隔离 —— 防止测试夹具写进生产库。

为什么放在 conftest.py：
pytest 在收集任何测试模块**之前**先导入本文件，因此这里写入的 DATABASE_URL
一定早于 app.config 的首次导入。而 app.config 只在导入时读一次环境变量
（见 app/config.py 的 `_db_url = os.getenv("DATABASE_URL", "")`），
导入之后再改环境变量不生效 —— app.db.connection 已在模块级 `from app.config
import DATABASE_URL` 绑定了常量。

事故复盘（2026-12-05）：
tests/test_r4_queries.py 的 _ensure_db() 只在 `app.config` 尚未导入时才设临时库；
一旦被别的测试模块先导入，它就复用 app.config 选定的库，而 app.config 的默认值是
data/tracker.db。结果跑全量 pytest 时 14 条 `R4*` 夹具被写进生产库
（tmdb_id 991001-991025 / imdb_id 由 tmdb_id 派生），因 release_date 是
2026-09-12/13 与 2099-01-01 而长期霸占首屏。已清理，并在此堵住入口。

本文件做三件事：
1. 无条件把 DATABASE_URL 指向临时库（覆盖外部环境里可能设好的值）；
2. 兜底改写"已在本进程导入"的 app.config / app.db.connection 常量；
3. 会话启动时硬闸：库若指向生产 data/ 目录，直接失败而不是静默污染生产数据。
"""

import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROD_DATA_DIR = (REPO_ROOT / "data").resolve()

# 1) 强制指向临时库。用 mkdtemp 而非固定路径，避免并发/重复运行互相覆盖。
_TMP_DIR = tempfile.mkdtemp(prefix="streaming-pytest-db-")
_TEST_DB = os.path.join(_TMP_DIR, "test.db")
os.environ["DATABASE_URL"] = _TEST_DB


def _points_at_production(url) -> bool:
    """判断数据库路径是否落在仓库的 data/ 目录（即生产库所在处）。"""
    if not url:
        return False
    try:
        return Path(url).resolve().parent == PROD_DATA_DIR
    except (OSError, ValueError):
        return False


# 2) 兜底：正常情况下 app.config 还没被导入，走不到这里；
#    但若经由 -p 插件或 sitecustomize 提前导入过，改写它已绑定的常量。
if "app.config" in sys.modules:
    import app.config as _cfg

    if _points_at_production(getattr(_cfg, "DATABASE_URL", "")):
        _cfg.DATABASE_URL = _TEST_DB

if "app.db.connection" in sys.modules:
    import app.db.connection as _conn

    if _points_at_production(getattr(_conn, "DATABASE_URL", "")):
        _conn.DATABASE_URL = _TEST_DB


# 3) 硬闸：会话启动时复核，任何原因导致库指回生产目录都直接失败。
def pytest_sessionstart(session):
    offenders = []
    for mod_name in ("app.config", "app.db.connection", "app.maintenance"):
        module = sys.modules.get(mod_name)
        if module is None:
            continue
        url = getattr(module, "DATABASE_URL", "")
        if _points_at_production(url):
            offenders.append(f"{mod_name}.DATABASE_URL = {url}")
    if offenders:
        raise RuntimeError(
            "测试库指向生产 data/ 目录，拒绝执行（会污染生产数据）：\n  "
            + "\n  ".join(offenders)
        )
