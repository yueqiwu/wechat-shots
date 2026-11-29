# -*- coding: utf-8 -*-
"""1.0.12 存储位置自测：数据目录/默认导出目录便携化、设置不被自动改写、旧数据迁移。

运行：cd record-toolbox && python tools/test_storage.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

BASE = tempfile.mkdtemp(prefix="rtb-storage-")
INSTALL = os.path.join(BASE, "install")
DATA = os.path.join(BASE, "data")
os.makedirs(INSTALL, exist_ok=True)
os.makedirs(DATA, exist_ok=True)
os.environ["RTB_INSTALL_DIR"] = INSTALL
os.environ["RTB_DATA_DIR"] = DATA
os.environ["LOCALAPPDATA"] = os.path.join(BASE, "local")

from app import api, paths, settings  # noqa: E402
from app import bill  # noqa: E402

passed = 0
failed = 0


def check(name, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  [ok] {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name} {detail}")


print("环境变量 RTB_DATA_DIR/RTB_INSTALL_DIR 生效")
check("data_dir 使用 RTB_DATA_DIR", paths.data_dir() == os.path.abspath(DATA), paths.data_dir())
install_dir = os.path.join(INSTALL, "导出")
check("default_export_dir = 安装目录/导出", paths.default_export_dir() == install_dir, paths.default_export_dir())
check("default_export_dir 已创建", os.path.isdir(install_dir))
check("logs/sessions 位于数据目录", paths.logs_dir().startswith(os.path.abspath(DATA)))

print("默认设置与路径解析")
saved = settings.load()
check("默认 output_dir 为空", saved.get("output_dir") == "", saved.get("output_dir"))
check("api._resolve_output_root 默认 -> 安装目录/导出", api._resolve_output_root({}) == install_dir, api._resolve_output_root({}))
check("bill._output_dir 默认 -> 安装目录/导出", bill._output_dir({}) == install_dir, bill._output_dir({}))

print("流式导出落在默认目录且不再写回设置")
begin = api.export_begin({
    "meta": {"method": "手机截图", "range": "测试", "folderName": "存储位置测试", "stats": {"shots": 2}},
    "noOpen": True,
})
check("export.begin 成功", bool(begin.get("ok")), begin)
check("export.begin 目录在默认导出目录下", begin.get("dir", "").startswith(install_dir), begin.get("dir"))
api.export_page(begin["exportId"], 0, b"\x89PNG\r\n\x1a\n" + b"x" * 32)
finish = api.export_finish({"exportId": begin["exportId"], "noOpen": True})
check("export.finish 成功", bool(finish.get("ok")), finish)
check("导出页数=1", finish.get("pageCount") == 1, finish.get("pageCount"))
check("导出后 output_dir 仍为空（不被自动改写）", settings.load().get("output_dir") == "", settings.load().get("output_dir"))

print("旧数据迁移（settings 迁移并清洗临时目录、模板迁移）")
legacy = paths.legacy_data_dir()
os.makedirs(legacy, exist_ok=True)
with open(os.path.join(legacy, "settings.json"), "w", encoding="utf-8") as fh:
    json.dump({"output_dir": os.path.join(tempfile.gettempdir(), "rtb-old-output"), "theme": "dark"}, fh)
tpl_dir = os.path.join(legacy, "bill-templates")
os.makedirs(tpl_dir, exist_ok=True)
with open(os.path.join(tpl_dir, "支出明细模板.docx"), "wb") as fh:
    fh.write(b"legacy-template")
paths._MIGRATED = False
paths._migrate_legacy_data()
with open(os.path.join(DATA, "settings.json"), encoding="utf-8") as fh:
    migrated = json.load(fh)
check("迁移后 theme 保留", migrated.get("theme") == "dark", migrated.get("theme"))
check("迁移后临时 output_dir 被清空", migrated.get("output_dir") == "", migrated.get("output_dir"))
check("自定义模板已迁移", os.path.isfile(os.path.join(DATA, "bill-templates", "支出明细模板.docx")))

print("安装目录不可写时回退 %LOCALAPPDATA%")
blocked = os.path.join(BASE, "blocked-file")
with open(blocked, "w", encoding="utf-8") as fh:
    fh.write("x")
os.environ.pop("RTB_DATA_DIR", None)
os.environ["RTB_INSTALL_DIR"] = blocked
check("数据目录回退旧位置", paths.data_dir() == paths.legacy_data_dir(), paths.data_dir())
os.environ["RTB_DATA_DIR"] = DATA
os.environ["RTB_INSTALL_DIR"] = INSTALL

print("-" * 60)
print(f"PASSED {passed} / FAILED {failed}")
if failed:
    sys.exit(1)
print("ALL STORAGE TESTS PASSED")
