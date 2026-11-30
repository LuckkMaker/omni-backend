"""设备目录 database.py 离线回归测试（无硬件、无后端进程）

对应问题：设置页「芯片管理」每次切 tab 都重新拉设备列表，Pack 导入上千条
芯片后整页要几十秒才出来。根因有两处 O(n²)：

1. ``is_target_registered`` 逐设备调用 ``get_device`` → ``_read_all``，
   每次都 ``ET.parse`` 两份 XML（2000 条芯片时 ``GET /api/devices`` ≈ 40s）；
2. ``import_pack`` 逐台 ``upsert_device``，每次重写整份用户库 XML。

覆盖：
- 解析缓存按文件签名命中：多次列表/可用性计算只解析固定次数，与设备数无关；
- 写入后缓存立即失效：新增设备马上能读到；
- ``available_map`` 与单设备 ``is_target_registered`` 语义一致（内置/Pack/FLM/custom）；
- ``upsert_devices`` / ``delete_devices`` 只写一次用户库，且不碰内置型号。

运行: python test_device_catalog.py
"""

import importlib
import json
import os
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET

LINK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, LINK_DIR)

TMP = tempfile.mkdtemp(prefix="omni-db-test-")
os.environ["OMNI_DATA_DIR"] = TMP

import core.database as database  # noqa: E402

# 让 OMNI_DATA_DIR 生效（模块在 import 时解析数据目录）
database = importlib.reload(database)
database.ensure_initialized()

failures: list[str] = []


def check(name: str, cond: bool) -> None:
    if cond:
        print(f"  PASS  {name}")
    else:
        failures.append(name)
        print(f"  FAIL  {name}")


def make_device(part_number: str, source: str = "pack", pack: str | None = "Bench.Pack") -> dict:
    device = {
        "part_number": part_number,
        "vendor": "Bench",
        "display_name": part_number,
        "core": "Cortex-M4",
        "flash_size": 256,
        "ram_size": 64,
        "flash_base_address": "0x08000000",
        "ram_base_address": "0x20000000",
        "source": source,
    }
    if pack is not None:
        device["pack"] = pack
    return device


BUILTIN_TOTAL = database.get_source_summary()["builtin"]
BUILTIN_PN = next(d["part_number"] for d in database.list_devices() if d.get("source") == "builtin")

print("== 预置 Pack 芯片 ==")
N = 200
database.upsert_devices([make_device(f"BENCH{i:04d}") for i in range(N)])
devices = database.list_devices()
check(f"设备数 = 内置 {BUILTIN_TOTAL} + Pack {N}", len(devices) == BUILTIN_TOTAL + N)
check("Pack 芯片带 pack 名", all(d.get("pack") == "Bench.Pack" for d in devices if d["part_number"].startswith("BENCH")))

print("== 解析缓存：多次查询不重复解析 XML ==")
database.list_devices()  # 预热缓存
database.available_map(devices)
_orig_parse = ET.parse
_parse_calls = {"n": 0}


def _counting_parse(*args, **kwargs):
    _parse_calls["n"] += 1
    return _orig_parse(*args, **kwargs)


ET.parse = _counting_parse
try:
    for _ in range(3):
        listed = database.list_devices()
        database.available_map(listed)
        database.get_source_summary()
finally:
    ET.parse = _orig_parse
check(f"3 轮列表+可用性+统计只解析 0 次（实际 {_parse_calls['n']}）", _parse_calls["n"] == 0)

print("== 写入后缓存立即失效 ==")
database.add_device(make_device("NEWCHIP", source="custom", pack=None))
check("新增后单查可见", database.get_device("NEWCHIP") is not None)
check("新增后列表可见", any(d["part_number"] == "NEWCHIP" for d in database.list_devices()))
check("新增后统计 +1", database.get_source_summary()["custom"] == 1)

print("== available_map 语义 ==")
packs_dir = os.path.join(TMP, "packs")
os.makedirs(packs_dir, exist_ok=True)
pack_file = os.path.join(packs_dir, "Bench.Pack")
with open(pack_file, "w", encoding="utf-8") as f:
    f.write("dummy")
with open(os.path.join(packs_dir, "installed_packs.json"), "w", encoding="utf-8") as f:
    json.dump([{"name": "Bench.Pack", "version": "1.0", "filename": "Bench.Pack", "path": pack_file}], f)

availability = database.available_map([
    {"part_number": BUILTIN_PN, "source": "builtin"},
    {"part_number": "BENCH0000", "source": "pack", "pack": "Bench.Pack"},
    {"part_number": "GONE", "source": "pack", "pack": "NoSuch.Pack"},
    {"part_number": "CUSTOM1", "source": "custom"},
    {"part_number": "FLM1", "source": "flm", "flm_path": ""},
])
check("内置始终可用", availability[BUILTIN_PN] is True)
check("Pack 文件存在 → 可用", availability["BENCH0000"] is True)
check("Pack 未安装 → 不可用", availability["GONE"] is False)
check("custom（无驱动）→ 不可用", availability["CUSTOM1"] is False)
check("FLM 路径为空 → 不可用", availability["FLM1"] is False)

os.remove(pack_file)
check(
    "Pack 文件缺失 → 不可用",
    database.available_map([{"part_number": "BENCH0000", "source": "pack", "pack": "Bench.Pack"}])["BENCH0000"]
    is False,
)

print("== 单查与批量一致 ==")
check(
    "Pack 芯片：is_target_registered == available_map",
    database.is_target_registered("BENCH0001")
    == database.available_map([database.get_device("BENCH0001")])["BENCH0001"],
)
check("内置芯片单查可用", database.is_target_registered(BUILTIN_PN) is True)
check("未知型号单查不可用", database.is_target_registered("NO_SUCH_CHIP") is False)

print("== 批量写入只落一次盘 ==")
_orig_write = database._write_xml
_write_calls = {"n": 0}


def _counting_write(root, path):
    _write_calls["n"] += 1
    return _orig_write(root, path)


database._write_xml = _counting_write
try:
    database.upsert_devices([make_device(f"BULK{i:03d}") for i in range(100)])
    check(f"批量 upsert 写 1 次（实际 {_write_calls['n']}）", _write_calls["n"] == 1)
    check("批量 upsert 全部落库", sum(1 for d in database.list_devices() if d["part_number"].startswith("BULK")) == 100)

    _write_calls["n"] = 0
    removed = database.delete_devices([f"BULK{i:03d}" for i in range(100)])
    check(f"批量删除写 1 次（实际 {_write_calls['n']}）", _write_calls["n"] == 1)
    check("批量删除数量正确", removed == 100)
    check("批量删除后列表干净", not any(d["part_number"].startswith("BULK") for d in database.list_devices()))

    _write_calls["n"] = 0
    database.upsert_devices([{"part_number": BUILTIN_PN, "source": "pack", "pack": "Bench.Pack"}])
    check("批量 upsert 不覆盖内置型号", database.get_device(BUILTIN_PN)["source"] == "builtin")
    check("批量删除内置返回 0", database.delete_devices([BUILTIN_PN]) == 0)
finally:
    database._write_xml = _orig_write

print("== 缓存副本隔离：改返回的 dict 不污染缓存 ==")
first = database.get_device("BENCH0002")
first["display_name"] = "HACKED"
first["pack"] = "HACKED.Pack"
check("改动不回写缓存", database.get_device("BENCH0002")["display_name"] == "BENCH0002")

shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"RESULT: {len(failures)} FAILED -> {failures}")
    sys.exit(1)
print("RESULT: ALL PASS")
