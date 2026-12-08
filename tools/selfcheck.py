#!/usr/bin/env python3
"""端到端实测：在临时目录生成模拟带卷，用 Flask 测试客户端走真实路由。

覆盖：
  1. 断尾段（结束块不全）在扫描期即标不可用，且正文其实完好
  2. 缺件、摘要不符在核验期标不可用
  3. 先列待验项 → 按需核验；整卷核验与查找核验的读量分桶精确到账
  4. 差异包 + 全量基线都验过且编号、摘要匹配才开放下载；闸门返回 403
  5. 同号基线：两个 10 号全量段，差异包凭登记摘要各归其主；
     登记了不存在摘要的差异包得到明确原因
"""
from __future__ import annotations

import os
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import make_fixtures  # noqa: E402
import tapelib  # noqa: E402

TMP = tempfile.mkdtemp(prefix="tape-selfcheck-")
make_fixtures.build_all(TMP)
os.environ["TAPES_ROOT"] = TMP

import app as web  # noqa: E402

CLIENT = web.app.test_client()
FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        FAILS.append(name)


def body_bytes(seg_path: str) -> int:
    """段内全部成员正文字节（meta+manifest+payload），即核验一次的应读量。"""
    total = 0
    with tarfile.open(seg_path, "r:") as tf:
        for m in tf.getmembers():
            if m.isfile():
                total += m.size
    return total


def seg(vol: str, seq: int) -> str:
    return os.path.join(TMP, vol, f"seg-{seq:04d}.tar")


def snap() -> dict:
    return tapelib.LEDGER.snapshot()


print(f"== 带段库: {TMP} ==\n-- 0. 断尾段的结构断言 --")
p3 = seg("vol-b", 3)
size3 = os.path.getsize(p3)
with open(p3, "rb") as fh:
    fh.seek(-1024, os.SEEK_END)
    tail = fh.read(1024)
check("断尾段长度仍是 512 整数倍", size3 % 512 == 0, f"size={size3}")
check("断尾段末尾 1024 字节非全零，但最后一个块是零块（只剩一个结束块）",
      tail != b"\0" * 1024 and tail[512:] == b"\0" * 512)
with tarfile.open(p3, "r:") as tf:
    names = tf.getnames()
check("断尾段正文其实完好（meta/manifest/payload 均可列出）",
      {"meta.json", "manifest.json", "payload/db/base.sql"} <= set(names))
check("check_end_blocks 能报出原因", tapelib.check_end_blocks(p3) is not None)

print("\n-- 1. 扫描重建目录：结构坏的即标不可用，其余列待验项，零校验读量 --")
r = CLIENT.get("/volume/vol-b")
check("GET /volume/vol-b 200", r.status_code == 200)
html = r.get_data(as_text=True)
check("页面列出待验项", "待核验" in html)
check("页面标出结束块不全", "结束块不全" in html)
cat_b = web.get_catalog("vol-b")
by_name = {s.name: s for s in cat_b.segments}
check("seg-0003 扫描期即不可用", by_name["seg-0003.tar"].status == tapelib.BAD)
check("seg-0003 原因=结束块不全", by_name["seg-0003.tar"].reason.startswith("结束块不全"))
check("断尾段的备份号仍可从 meta 读出（便于定位同号基线）",
      by_name["seg-0003.tar"].backup_no == 3)
check("其余段均为待核验",
      all(s.status == tapelib.PENDING for n, s in by_name.items() if n != "seg-0003.tar"))
check("扫描不产生校验读量", snap() == {"rebuild": 0, "lookup": 0}, str(snap()))

print("\n-- 2. 先列待验项后按需核验：查找 2 号差异包（读量应计入查找桶） --")
before = snap()
r = CLIENT.get("/volume/vol-b/lookup?no=2")
html = r.get_data(as_text=True)
check("查找 2 号差异包 200", r.status_code == 200)
check("基线合格并开放下载", "下载差异包段" in html and "下载基线全量段" in html)
check("命中的基线是 seg-0001.tar", "seg-0001.tar" in html)
after = snap()
expect = body_bytes(seg("vol-b", 1)) + body_bytes(seg("vol-b", 2))
check("查找桶读量 == 差异包+基线两段正文", after["lookup"] - before["lookup"] == expect,
      f"实际 {after['lookup'] - before['lookup']}，应为 {expect}")
check("重建桶不受影响", after["rebuild"] == before["rebuild"])

print("\n-- 3. 下载闸门 --")
before = snap()
r = CLIENT.get("/volume/vol-b/download/seg-0002.tar")
check("合格差异包可下载", r.status_code == 200 and len(r.get_data()) == os.path.getsize(seg("vol-b", 2)))
r = CLIENT.get("/volume/vol-b/download/seg-0001.tar")
check("合格全量可下载", r.status_code == 200)
check("已验段重复下载零新增读量", snap() == before, str(snap()))
r = CLIENT.get("/volume/vol-b/download/seg-0003.tar")
check("断尾段下载被拒 403", r.status_code == 403)
check("拒绝页说明结束块不全", "结束块不全" in r.get_data(as_text=True))
check("拒绝断尾段不产生读量", snap() == before)

print("\n-- 4. 整卷核验（读量计入重建桶） --")
before = snap()
r = CLIENT.post("/volume/vol-b/verify-all")
check("POST verify-all 302 回跳", r.status_code == 302)
after = snap()
verified_now = [4, 5, 6, 7, 8, 9]  # 1、2 已在查找时验过，3 扫描期已判坏
expect = sum(body_bytes(seg("vol-b", i)) for i in verified_now)
check("重建桶读量 == 本次新核验 6 段正文", after["rebuild"] - before["rebuild"] == expect,
      f"实际 {after['rebuild'] - before['rebuild']}，应为 {expect}")
check("seg-0005 缺件", by_name["seg-0005.tar"].reason.startswith("缺件"),
      by_name["seg-0005.tar"].reason)
check("seg-0006 摘要不符", by_name["seg-0006.tar"].reason.startswith("摘要不符"),
      by_name["seg-0006.tar"].reason)
check("seg-0004 自身核验通过（基线问题不影响本段结论）",
      by_name["seg-0004.tar"].status == tapelib.OK)

print("\n-- 5. 基线问题的原因说明（其余恢复点照常） --")
r = CLIENT.get("/volume/vol-b/lookup?no=4")
html = r.get_data(as_text=True)
check("4 号差异包：基线断尾未过核验", "未通过核验：结束块不全" in html)
check("4 号差异包不开放下载", "下载未开放" in html)
r = CLIENT.get("/volume/vol-b/download/seg-0004.tar")
check("4 号差异包下载被拒 403", r.status_code == 403)
r = CLIENT.get("/volume/vol-b/lookup?no=7")
check("7 号差异包：基线 42 号不存在", "不存在" in r.get_data(as_text=True))
r = CLIENT.get("/volume/vol-b/lookup?no=8")
html = r.get_data(as_text=True)
check("8 号差异包：基线 2 号是差异包，不能互为基线", "不能互为基线" in html)
r = CLIENT.get("/volume/vol-b/lookup?no=9")
html = r.get_data(as_text=True)
check("9 号差异包：同号（自身）基线被拒", "seg-0009.tar（差异）" in html and "不能互为基线" in html)

print("\n-- 6. 同号基线卷 vol-c：凭摘要各归其主 --")
cat_c = web.get_catalog("vol-c")
fulls10 = [s for s in cat_c.segments if s.backup_no == 10]
check("vol-c 有两个 10 号全量段", len([s for s in fulls10 if s.kind == "full"]) == 2)
before = snap()
r = CLIENT.get("/volume/vol-c/lookup?no=11")
html = r.get_data(as_text=True)
check("11 号差异包命中同号中的 seg-0002.tar", "合格基线" in html and "seg-0002.tar" in html)
check("页面提示存在 2 个 10 号段", "2 个 10 号段" in html)
r = CLIENT.get("/volume/vol-c/lookup?no=13")
html = r.get_data(as_text=True)
check("13 号差异包命中同号中的 seg-0001.tar", "合格基线" in html and "seg-0001.tar" in html)
r = CLIENT.get("/volume/vol-c/lookup?no=12")
html = r.get_data(as_text=True)
check("12 号差异包：摘要谁都不符，无合格基线", "摘要与差异包登记不符" in html and "下载未开放" in html)
r = CLIENT.get("/volume/vol-c/download/seg-0004.tar")
check("12 号差异包下载被拒 403", r.status_code == 403)
after = snap()
expect = sum(body_bytes(seg("vol-c", i)) for i in range(1, 6))
check("vol-c 三次查找的读量 == 5 段正文（基线候选只验一次）",
      after["lookup"] - before["lookup"] == expect,
      f"实际 {after['lookup'] - before['lookup']}，应为 {expect}")
check("vol-c 查找期间重建桶零增长", after["rebuild"] == before["rebuild"])
r = CLIENT.get("/volume/vol-c/lookup?no=10")
check("查找全量备份号给出提示", "全量备份而非差异包" in r.get_data(as_text=True))

print("\n-- 7. 规范卷 vol-a 全流程 --")
CLIENT.post("/volume/vol-a/verify-all")
r = CLIENT.get("/volume/vol-a/lookup?no=5")
html = r.get_data(as_text=True)
check("5 号差异包合格基线 seg-0003.tar", "合格基线" in html and "seg-0003.tar" in html)
r = CLIENT.get("/volume/vol-a/download/seg-0005.tar")
check("5 号差异包可下载", r.status_code == 200)

print("\n-- 8. 台账清零 --")
CLIENT.post("/reset-reads")
check("清零后两桶归零", snap() == {"rebuild": 0, "lookup": 0})

print(f"\n== 结果: {'全部通过' if not FAILS else f'{len(FAILS)} 项失败: {FAILS}'} ==")
sys.exit(1 if FAILS else 0)
