#!/usr/bin/env python3
"""端到端实测：在临时目录生成模拟带卷，用 Flask 测试客户端走真实路由。

覆盖：
  1. 断尾段（结束块不全）在扫描期即标不可用，且正文其实完好
  2. 缺件、摘要不符在核验期标不可用
  3. 先列待验项 → 按需核验；整卷核验与查找核验的读量分桶精确到账
  4. 差异包 + 全量基线都验过且编号、摘要匹配才开放下载；闸门返回 403
  5. 同号基线：两个 10 号全量段，差异包凭登记摘要各归其主；
     登记了不存在摘要的差异包得到明确原因
  6. 同卷交错：整卷核验读带期间另一值班员重扫同一卷，旧核验标过期，
     完成提示与页面当前（新世代）目录严格对应，旧结论不写入新目录；
     新目录按原规则核验并放行下载
  7. 重扫失败（注入扫描异常 / 卷目录消失）时说明原因，保留当时有效
     目录与核验进度；恢复后重扫可正常换代
  8. 跨卷查找/下载：同卷交错期间其他卷的查找与下载不被阻塞、读量分账
"""
from __future__ import annotations

import os
import sys
import tarfile
import tempfile
import threading
import time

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

# ======================================================================
# 以下为目录世代 / 并发交错修复的新增实测
# ======================================================================

def make_pair_volume(vol: str, seed: str, base_n: int = 2048,
                     delta_n: int = 1024) -> str:
    """造一个“1 号全量 + 2 号差异（凭摘要配 1 号基线）”的合格卷，返回目录。"""
    d = os.path.join(TMP, vol)
    os.makedirs(d, exist_ok=True)
    digest = make_fixtures.build_segment(
        os.path.join(d, "seg-0001.tar"), 1, "full",
        {"db/base.sql": make_fixtures.content(f"{seed}-base", base_n),
         "db/config.ini": make_fixtures.content(f"{seed}-cfg", 256)})
    make_fixtures.build_segment(
        os.path.join(d, "seg-0002.tar"), 2, "diff",
        {"db/delta-0002.sql": make_fixtures.content(f"{seed}-delta", delta_n)},
        baseline_no=1, baseline_sha256=digest)
    return d


def install_park_hook(vol_dir: str):
    """把 tapelib.verify_segment 包成：命中 vol_dir 的段时停在读带处。

    返回 (real_verify, entered, release)；钩子已安装到 tapelib，
    调用方事后恢复 tapelib.verify_segment 并 set(release)。
    """
    real_verify = tapelib.verify_segment
    entered = threading.Event()
    release = threading.Event()

    def hook(seg, meter):
        if os.path.dirname(seg.path) == vol_dir:
            entered.set()
            if not release.wait(timeout=20):
                raise RuntimeError("park hook 等待 release 超时")
        return real_verify(seg, meter)

    tapelib.verify_segment = hook
    return real_verify, entered, release


print("\n-- 9. 同卷交错：整卷核验读带中重扫同一卷，旧核验过期、提示对应新目录 --")
vd = make_pair_volume("vol-d", "d-pair", base_n=2048, delta_n=1024)
make_fixtures.build_segment(os.path.join(vd, "seg-0003.tar"), 3, "full",
                             {"db/base3.sql": make_fixtures.content("d3-base", 3072)})
ve = make_pair_volume("vol-e", "e-pair", base_n=2048, delta_n=1024)

cD = web.app.test_client()   # 值班员 A：整卷核验 vol-d
cR = web.app.test_client()   # 值班员 B：重扫 vol-d
cX = web.app.test_client()   # 值班员 C：其他卷查找/下载
cD2 = web.app.test_client()  # 值班员 A 的第二个请求（重复整卷核验）

r = cD.get("/volume/vol-d")
html = r.get_data(as_text=True)
check("vol-d 初始页 200 并标注第 1 代目录", r.status_code == 200 and "第 1 代" in html)
cat_d1 = web.get_catalog("vol-d")
rt_d = web.REGISTRY.runtime("vol-d")
check("vol-d 初始目录=第 1 代、3 段全待验",
      cat_d1.generation == 1 and len(cat_d1.segments) == 3
      and all(s.status == tapelib.PENDING for s in cat_d1.segments))

real_v, d_entered, d_release = install_park_hook(vd)
v_out: dict = {}
t_v = threading.Thread(
    target=lambda: v_out.update(status=cD.post("/volume/vol-d/verify-all").status_code),
    daemon=True)
t_v.start()
check("交错前置：旧整卷核验已进入读带（钩子命中 vol-d）", d_entered.wait(5))
with rt_d.lock:
    active = rt_d.active_run
check("交错中：active_run 绑定第 1 代且为 running",
      active is not None and active.generation == 1
      and active.status == tapelib.RUN_RUNNING and active.total == 3)

# 同一卷已有整卷核验时，重复触发被礼貌拒绝（不互踩）
r = cD2.post("/volume/vol-d/verify-all")
html2 = cD2.get("/volume/vol-d").get_data(as_text=True)
check("同卷核验进行中再次整卷核验被提示等待",
      r.status_code == 302 and "已有一次整卷核验正在读带" in html2)

# 交错窗口内：跨卷查找/下载必须照常办理，且不被 vol-d 的读带阻塞
ledger_before_cross = snap()
t0 = time.monotonic()
r = cX.get("/volume/vol-e/lookup?no=2")
dt_e = time.monotonic() - t0
html_e = r.get_data(as_text=True)
check("交错期间跨卷查找 vol-e 合格并开放下载",
      r.status_code == 200 and "下载差异包段" in html_e and "seg-0001.tar" in html_e)
r = cX.get("/volume/vol-e/download/seg-0002.tar")
check("交错期间跨卷下载 vol-e 差异段 200",
      r.status_code == 200
      and len(r.get_data()) == os.path.getsize(os.path.join(ve, "seg-0002.tar")))
r = cX.get("/volume/vol-b/lookup?no=2")
check("交错期间 vol-b 查找不受影响（缓存基线）",
      r.status_code == 200 and "下载差异包段" in r.get_data(as_text=True))
r = cX.get("/volume/vol-c/lookup?no=13")
check("交错期间 vol-c 同号基线查找不受影响",
      r.status_code == 200 and "seg-0001.tar" in r.get_data(as_text=True))
check("跨卷办理耗时远小于旧核验挂起窗口（未等重扫/核验）",
      dt_e < 5 and t_v.is_alive(), f"vol-e 查找耗时 {dt_e:.2f}s")
cross_snap = snap()
expect_e = body_bytes(os.path.join(ve, "seg-0001.tar")) + body_bytes(
    os.path.join(ve, "seg-0002.tar"))
check("跨卷新核验读量精确进查找桶，重建桶在旧核验提交前为零增量",
      cross_snap["lookup"] - ledger_before_cross["lookup"] == expect_e
      and cross_snap["rebuild"] == ledger_before_cross["rebuild"],
      f"lookup 增量 {cross_snap['lookup'] - ledger_before_cross['lookup']} / 期望 {expect_e}")

# 旧核验仍在读带时，B 重扫同一卷：立即切换新世代并把旧运行标过期
r = cR.post("/volume/vol-d/rescan")
check("交错：重扫请求 302", r.status_code == 302)
cat_d2 = web.get_catalog("vol-d")
check("交错：当前目录切换为全新的第 2 代对象",
      cat_d2 is not cat_d1 and cat_d2.generation == 2)
check("交错：新目录 3 段全部待验且无摘要（旧结论零泄漏）",
      all(s.status == tapelib.PENDING and s.digest is None
          and s.reason == "" for s in cat_d2.segments))
with rt_d.lock:
    ar = rt_d.active_run
check("交错：未结束的旧核验被标 stale 并记录被第 2 代取代",
      ar is not None and ar.generation == 1 and ar.status == tapelib.RUN_STALE
      and ar.superseded_by == 2)
st = cX.get("/volume/vol-d/verify-status").get_json()
check("状态接口反映当前世代=2 且旧运行已过期",
      st["generation"] == 2 and st["active"] is not None
      and st["active"]["status"] == "stale" and st["active"]["generation"] == 1)

# 放旧核验收尾
d_release.set()
t_v.join(15)
tapelib.verify_segment = real_v
check("交错：旧核验线程正常返回 302",
      not t_v.is_alive() and v_out.get("status") == 302, str(v_out))

# A 的会话里是旧核验的完成提示；页面渲染的是第 2 代新目录
html_a = cD.get("/volume/vol-d").get_data(as_text=True)
check("修复点：A 的完成提示明确旧世代已过期、对应当前第 2 代",
      "已标记为过期" in html_a and "针对第 1 代旧目录" in html_a
      and "当前第 2 代目录" in html_a)
check("修复点：页面不再出现与新目录矛盾的“第 2 代目录·整卷核验完成”",
      "第 2 代目录 · 整卷核验完成" not in html_a)
check("修复点：页面表格与新目录对应——恰好 3 个“待核验”",
      html_a.count('class="st-pending">待核验</span>') == 3)
check("修复点：页面渲染琥珀色过期横幅（真实横幅元素）",
      'class="card banner banner-stale"' in html_a
      and "不对应（已过期）" in html_a and "第 1 代" in html_a)
html_r = cR.get("/volume/vol-d").get_data(as_text=True)
check("重扫操作方看到换代成功与旧核验过期说明",
      "切换为第 2 代目录" in html_r and "已标记为过期" in html_r)
check("旧目录 G1 的核验结论只写在旧对象上（3 段均可用）",
      sum(1 for s in cat_d1.segments if s.status == tapelib.OK) == 3)
check("注册表当前目录仍是 G2（旧结论未污染当前目录）",
      web.REGISTRY.current("vol-d") is cat_d2)
s9 = snap()
expect_d = sum(body_bytes(os.path.join(vd, f"seg-{i:04d}.tar")) for i in (1, 2, 3))
check("旧核验真实读带的正文读量仍如实且精确计入重建桶",
      s9["rebuild"] == expect_d,
      f"rebuild={s9['rebuild']}，vol-d 三段正文={expect_d}")

# 新目录按原规则：整卷核验 → 完成提示与第 2 代页面一致 → 查找/下载放行
r = cD.post("/volume/vol-d/verify-all")
check("新目录：整卷核验 302", r.status_code == 302)
html = cD.get("/volume/vol-d").get_data(as_text=True)
check("新目录：绿色完成横幅与提示均绑定第 2 代且本次新核验 3 段",
      'class="card banner banner-done"' in html
      and "第 2 代目录 · 整卷核验完成" in html and "本次新核验 3 段" in html)
check("新目录：3 段全部可用且段摘要已填",
      all(s.status == tapelib.OK and bool(s.digest) for s in cat_d2.segments))
r = cX.get("/volume/vol-d/lookup?no=2")
html = r.get_data(as_text=True)
check("新目录：2 号差异包按原规则配到 1 号基线并开放下载",
      r.status_code == 200 and "合格基线" in html and "seg-0001.tar" in html
      and "下载差异包段" in html)
r = cX.get("/volume/vol-d/download/seg-0002.tar")
check("新目录：差异包段下载 200 且字节完整",
      r.status_code == 200
      and len(r.get_data()) == os.path.getsize(os.path.join(vd, "seg-0002.tar")))
r = cX.get("/volume/vol-d/download/seg-0001.tar")
check("新目录：基线全量段下载 200", r.status_code == 200)
r = cX.get("/volume/vol-d/download/seg-0003.tar")
check("新目录：3 号全量段可直接下载 200", r.status_code == 200)

print("\n-- 10. 重扫失败：说明原因，保留当时有效的目录和核验进度 --")
vf = make_pair_volume("vol-f", "f-pair", base_n=2048, delta_n=1024)
cF = web.app.test_client()
r = cF.get("/volume/vol-f")
check("vol-f 初始页 200、第 1 代", r.status_code == 200 and "第 1 代" in r.get_data(as_text=True))
cat_f1 = web.get_catalog("vol-f")
r = cF.post("/volume/vol-f/verify/seg-0001.tar")
check("vol-f：先单段核验 seg-0001 制造进度（302）", r.status_code == 302)
check("vol-f：seg-0001 已可用", cat_f1.by_name("seg-0001.tar").status == tapelib.OK)

orig_scan = tapelib.scan_volume

def boom_scan(volume, path):
    raise OSError("模拟带段目录读取失败（注入故障）")

tapelib.scan_volume = boom_scan
try:
    r = cF.post("/volume/vol-f/rescan")
finally:
    tapelib.scan_volume = orig_scan
check("注入扫描故障：重扫仍返回 302（不出现 500）", r.status_code == 302)
html = cF.get("/volume/vol-f").get_data(as_text=True)
check("重扫失败原因在页面明确说明",
      "重新扫描失败" in html and "模拟带段目录读取失败（注入故障）" in html)
check("失败后页面仍展示保留的第 1 代目录", "当前目录：第 1 代" in html)
check("失败后注册表目录对象未换、世代仍为 1",
      web.get_catalog("vol-f") is cat_f1
      and web.REGISTRY.runtime("vol-f").generation == 1)
check("失败保留核验进度：seg-0001 可用、seg-0002 待验",
      cat_f1.by_name("seg-0001.tar").status == tapelib.OK
      and cat_f1.by_name("seg-0002.tar").status == tapelib.PENDING)
check("页面显示红色错误横幅（真实横幅元素）",
      'class="card banner banner-error"' in html)
r = cF.post("/volume/vol-f/rescan")
check("故障排除后重扫成功 302", r.status_code == 302)
cat_f2 = web.get_catalog("vol-f")
html = cF.get("/volume/vol-f").get_data(as_text=True)
check("恢复后切换第 2 代、状态重置、错误横幅消失并提示换代",
      cat_f2 is not cat_f1 and cat_f2.generation == 2
      and all(s.status == tapelib.PENDING for s in cat_f2.segments)
      and 'class="card banner banner-error"' not in html
      and "切换为第 2 代目录" in html)

# 真实文件系统故障：把卷目录改名移走，重扫应报原因且旧目录继续可用
vg = os.path.join(TMP, "vol-g")
os.makedirs(vg, exist_ok=True)
make_fixtures.build_segment(os.path.join(vg, "seg-0001.tar"), 1, "full",
                            {"db/x.sql": make_fixtures.content("g1-base", 512)})
cG = web.app.test_client()
check("vol-g 初始页 200", cG.get("/volume/vol-g").status_code == 200)
cat_g1 = web.get_catalog("vol-g")
os.rename(vg, vg + "-gone")
try:
    r = cG.post("/volume/vol-g/rescan")
    check("卷目录消失：重扫 302 而非 404/500", r.status_code == 302)
    html = cG.get("/volume/vol-g").get_data(as_text=True)
    check("卷目录消失：页面说明不可访问原因",
          "重新扫描失败" in html and "带卷目录不存在或不是目录" in html)
    check("卷目录消失：内存中旧目录仍可展示且段行保留",
          web.get_catalog("vol-g") is cat_g1 and "seg-0001.tar" in html)
finally:
    os.rename(vg + "-gone", vg)
r = cG.post("/volume/vol-g/rescan")
check("卷目录恢复后重扫成功并换代",
      r.status_code == 302 and web.get_catalog("vol-g").generation == 2)

print("\n-- 11. 跨卷查找：同卷核验挂起期间，全部既有卷查找/下载照常 --")
vh = make_pair_volume("vol-h", "h-pair", base_n=1024, delta_n=512)
cH = web.app.test_client()
check("vol-h 初始页 200", cH.get("/volume/vol-h").status_code == 200)
real_h, h_entered, h_release = install_park_hook(vh)
h_out: dict = {}
t_h = threading.Thread(
    target=lambda: h_out.update(status=cH.post("/volume/vol-h/verify-all").status_code),
    daemon=True)
t_h.start()
check("vol-h 核验已挂起在读带钩子", h_entered.wait(5))
try:
    r = cX.get("/volume/vol-a/lookup?no=5")
    check("跨卷查找 vol-a 5 号差异包合格（基线 seg-0003）",
          r.status_code == 200 and "合格基线" in r.get_data(as_text=True)
          and "seg-0003.tar" in r.get_data(as_text=True))
    r = cX.get("/volume/vol-a/download/seg-0005.tar")
    check("跨卷下载 vol-a 5 号差异包 200", r.status_code == 200)
    r = cX.get("/volume/vol-b/lookup?no=4")
    html = r.get_data(as_text=True)
    check("跨卷查找 vol-b 4 号：断尾基线原因仍如实给出",
          r.status_code == 200 and "未通过核验：结束块不全" in html)
    r = cX.get("/volume/vol-c/lookup?no=11")
    check("跨卷查找 vol-c 11 号命中同号基线 seg-0002",
          r.status_code == 200 and "seg-0002.tar" in r.get_data(as_text=True))
    r = cX.get("/volume/vol-e/lookup?no=2")
    check("跨卷查找 vol-e 仍合格", r.status_code == 200 and "下载差异包段" in r.get_data(as_text=True))
    st = cX.get("/volume/vol-h/verify-status").get_json()
    check("状态接口可观察挂起中的核验进度",
          st["generation"] == 1 and st["active"] is not None
          and st["active"]["status"] == "running" and st["active"]["total"] == 2)
finally:
    h_release.set()
    t_h.join(15)
    tapelib.verify_segment = real_h
check("vol-h 挂起核验释放后正常完成 302",
      not t_h.is_alive() and h_out.get("status") == 302, str(h_out))
deadline = time.monotonic() + 10
last_st = None
while time.monotonic() < deadline:
    last_st = cX.get("/volume/vol-h/verify-status").get_json()
    if last_st["last"] is not None and last_st["last"]["status"] == "done":
        break
    time.sleep(0.1)
check("状态接口最终报告第 1 代整卷核验 done（2 段）",
      last_st is not None and last_st["last"]["status"] == "done"
      and last_st["last"]["generation"] == 1 and last_st["last"]["new_verified"] == 2,
      str(last_st and last_st.get("last")))
html = cH.get("/volume/vol-h").get_data(as_text=True)
check("vol-h 页面显示与目录对应的完成横幅（真实横幅元素）",
      'class="card banner banner-done"' in html
      and "第 1 代目录 · 整卷核验完成" in html and "本次新核验 2 段" in html)

print(f"\n== 结果: {'全部通过' if not FAILS else f'{len(FAILS)} 项失败: {FAILS}'} ==")
sys.exit(1 if FAILS else 0)
