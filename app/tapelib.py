"""磁带段目录重建与校验核心库。

模拟场景：目录盘损坏，值班员从只读磁带段（编号的未压缩 tar 文件）重建目录，
并按差异包编号查找、下载配套恢复文件。

每个带段 tar 内约定三个部分：
  meta.json      段元信息：{"backup_no": int, "kind": "full"|"diff",
                            "baseline_no": int|null, "baseline_sha256": str|null,
                            "created": str, "label": str}
  manifest.json  SHA-256 清单：{"files": [{"path", "sha256", "size"}, ...]}
                 只登记 payload/ 下的正文成员，不含 meta/manifest 自身。
  payload/...    全量备份或差异包的正文文件。

段摘要（segment digest）= 对清单中 (path, sha256) 规范序列化后的 SHA-256，
差异包 meta 里的 baseline_sha256 登记的就是基线全量段的该值。

校验分三类不可用原因：
  结束块不全  尾部长度不是 512 整数倍，或末尾 1024 字节不是两个全零块
  缺件        缺 meta.json / manifest.json，或清单登记的成员在 tar 中不存在
  摘要不符    成员实际 SHA-256（或长度）与清单登记不一致

读量口径：ReadMeter 只统计校验过程中读取的 tar 成员"正文"字节
（meta/manifest/payload 的内容），不含 512 字节头块与零填充；
扫描列目录时读 meta 不计入校验读量。PhaseLedger 把读量按
"rebuild"（目录重建页触发）与 "lookup"（查找/下载页触发）两桶累计。

并发与目录世代：Catalog 带 generation；重扫成功即换代并原子切换
CatalogRegistry 中的当前目录。整卷核验绑定启动时的世代，核验返回时
若当前目录已换代，该次运行标记为 stale（过期），其结论只写旧
Catalog 的 Segment，绝不进入新目录；重扫失败则不切换，旧目录与
核验进度原样保留。各卷使用各自的 VolumeRuntime 锁，跨卷查找/下载
不被同卷重扫阻塞。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import threading
import time
from dataclasses import dataclass, field

BLOCK = 512
END_BLOCKS = 2                      # tar 档案末尾应有两个全零块
NUL_TRAILER = b"\0" * (BLOCK * END_BLOCKS)

META_NAME = "meta.json"
MANIFEST_NAME = "manifest.json"

PENDING = "pending"
OK = "ok"
BAD = "bad"

# 整卷核验运行（VerifyRun）状态
RUN_RUNNING = "running"   # 核验请求仍在逐段读带
RUN_DONE = "done"         # 收尾时所绑定的目录仍是当前目录
RUN_STALE = "stale"       # 核验期间目录被重扫换代，旧结论过期
RUN_ERROR = "error"       # 核验过程异常中断

# 不可用原因类别
R_TAIL = "结束块不全"
R_MISSING = "缺件"
R_DIGEST = "摘要不符"
R_STRUCT = "结构损坏"

PHASES = ("rebuild", "lookup")


class ReadMeter:
    """统计一次校验操作实际读取的成员正文字节数。"""

    def __init__(self) -> None:
        self.body_bytes = 0

    def add(self, n: int) -> None:
        self.body_bytes += n


class PhaseLedger:
    """进程级读量台账，按阶段（重建 / 查找）分桶累计。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._totals = {p: 0 for p in PHASES}

    def commit(self, phase: str, meter: ReadMeter) -> None:
        if phase not in PHASES:
            raise ValueError(f"未知阶段: {phase}")
        with self._lock:
            self._totals[phase] += meter.body_bytes

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._totals)

    def reset(self) -> None:
        with self._lock:
            for p in PHASES:
                self._totals[p] = 0


LEDGER = PhaseLedger()


def human_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def short_digest(d: str | None, n: int = 12) -> str:
    return (d or "")[:n] + "…" if d else "—"


def manifest_digest(files: list[dict]) -> str:
    """段摘要：对清单 (path, sha256) 按路径排序后规范序列化取 SHA-256。"""
    h = hashlib.sha256()
    for e in sorted(files, key=lambda e: e["path"]):
        h.update(e["path"].encode("utf-8"))
        h.update(b"\0")
        h.update(e["sha256"].encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


@dataclass
class Segment:
    name: str                       # 文件名，如 seg-0003.tar
    path: str
    size: int
    # 以下来自 meta.json（扫描时填入；读不到则为 None）
    backup_no: int | None = None
    kind: str | None = None         # "full" | "diff"
    baseline_no: int | None = None
    baseline_sha256: str | None = None
    label: str = ""
    file_count: int | None = None   # 清单登记的正文成员数（核验后可知）
    # 校验状态
    status: str = PENDING           # pending / ok / bad
    reason: str = ""                # 不可用原因（含类别前缀）
    digest: str | None = None       # 段摘要，核验通过时填入

    @property
    def kind_label(self) -> str:
        return {"full": "全量", "diff": "差异"}.get(self.kind or "", "未知")

    @property
    def status_label(self) -> str:
        return {PENDING: "待核验", OK: "可用", BAD: "不可用"}[self.status]

    def fail(self, category: str, detail: str) -> None:
        self.status = BAD
        self.reason = f"{category}：{detail}"


class Catalog:
    """一卷磁带的目录：若干带段。

    generation 是目录世代：每次成功重扫切换目录时由 CatalogRegistry 递增。
    整卷核验绑定启动时的世代；重扫后旧 Catalog 对象仍被旧核验线程持有，
    但其世代已不是当前世代，其核验结论不得写入新目录。
    """

    def __init__(self, volume: str, path: str, generation: int = 0) -> None:
        self.volume = volume
        self.path = path
        self.generation = generation
        self.segments: list[Segment] = []

    def by_name(self, name: str) -> Segment | None:
        for s in self.segments:
            if s.name == name:
                return s
        return None

    def by_backup_no(self, no: int) -> list[Segment]:
        return [s for s in self.segments if s.backup_no == no]

    @property
    def pending(self) -> list[Segment]:
        return [s for s in self.segments if s.status == PENDING]

    def counts(self) -> dict[str, int]:
        return {
            "total": len(self.segments),
            "pending": sum(1 for s in self.segments if s.status == PENDING),
            "ok": sum(1 for s in self.segments if s.status == OK),
            "bad": sum(1 for s in self.segments if s.status == BAD),
        }


@dataclass
class VerifyRun:
    """一次整卷核验的运行台账（绑定某个目录世代）。"""

    run_id: int
    generation: int
    total: int
    processed: int = 0
    body_bytes: int = 0
    new_verified: int = 0
    ok: int = 0
    bad: int = 0
    status: str = RUN_RUNNING
    superseded_by: int | None = None
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def snapshot(self) -> dict:
        return {
            "run_id": self.run_id,
            "generation": self.generation,
            "total": self.total,
            "processed": self.processed,
            "body_bytes": self.body_bytes,
            "new_verified": self.new_verified,
            "ok": self.ok,
            "bad": self.bad,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "error": self.error,
        }


class VolumeRuntime:
    """单卷的目录指针、世代计数与核验运行状态。锁只保护这些内存状态。"""

    def __init__(self, volume: str) -> None:
        self.volume = volume
        self.lock = threading.RLock()
        # verify_lock 让同一卷同一时刻只有一个整卷核验循环；
        # 重扫不获取它，因此可以立即切换目录并把旧核验标过期。
        self.verify_lock = threading.Lock()
        self.catalog: Catalog | None = None
        self.generation = 0
        self.active_run: VerifyRun | None = None
        self.last_run: VerifyRun | None = None
        self.last_rescan_error = ""
        self._run_seq = 0

    def next_run_id(self) -> int:
        self._run_seq += 1
        return self._run_seq


class CatalogRegistry:
    """进程内按卷管理目录世代与整卷核验运行（其他卷互不阻塞）。"""

    def __init__(self) -> None:
        self._runtimes: dict[str, VolumeRuntime] = {}
        self._runtimes_lock = threading.Lock()

    def runtime(self, volume: str) -> VolumeRuntime:
        with self._runtimes_lock:
            rt = self._runtimes.get(volume)
            if rt is None:
                rt = VolumeRuntime(volume)
                self._runtimes[volume] = rt
            return rt

    def current(self, volume: str) -> Catalog | None:
        rt = self.runtime(volume)
        with rt.lock:
            return rt.catalog

    def ensure_scanned(self, volume: str, path: str) -> Catalog:
        """取当前有效目录；首次访问时扫描并建档为第 1 代。"""
        rt = self.runtime(volume)
        with rt.lock:
            if rt.catalog is not None:
                return rt.catalog
        cat = scan_volume(volume, path)  # 扫描 IO 在锁外进行
        with rt.lock:
            if rt.catalog is None:
                rt.generation = 1
                cat.generation = 1
                rt.catalog = cat
            return rt.catalog

    def rescan(self, volume: str, path: str) -> tuple[Catalog, int | None]:
        """重扫并原子切换到新世代目录。

        扫描失败（目录不可读、listdir 出错等）时异常向上抛出，
        此刻尚未触碰当前目录与进度，调用方保留旧目录即可。
        扫描成功后切换指针，并把仍在运行的旧整卷核验标为过期。
        返回 (新目录, 被取代的旧运行世代或 None)。
        """
        rt = self.runtime(volume)
        cat = scan_volume(volume, path)  # 可能抛异常；失败则状态不变
        superseded_gen: int | None = None
        with rt.lock:
            rt.generation += 1
            cat.generation = rt.generation
            if rt.active_run is not None and rt.active_run.status == RUN_RUNNING:
                rt.active_run.status = RUN_STALE
                rt.active_run.superseded_by = rt.generation
                superseded_gen = rt.active_run.generation
            rt.catalog = cat
            rt.last_rescan_error = ""
        return cat, superseded_gen

    def record_rescan_error(self, volume: str, reason: str) -> None:
        rt = self.runtime(volume)
        with rt.lock:
            rt.last_rescan_error = reason

    def clear_rescan_error(self, volume: str) -> None:
        rt = self.runtime(volume)
        with rt.lock:
            rt.last_rescan_error = ""

    def begin_run(self, cat: Catalog, total: int) -> VerifyRun:
        rt = self.runtime(cat.volume)
        with rt.lock:
            run = VerifyRun(run_id=rt.next_run_id(),
                            generation=cat.generation, total=total)
            rt.active_run = run
            return run

    def update_run(self, run: VerifyRun, processed: int, body_bytes: int) -> None:
        run.processed = processed
        run.body_bytes = body_bytes

    def finish_run(self, run: VerifyRun, cat: Catalog, new_verified: int,
                   ok: int, bad: int, body_bytes: int,
                   error: str = "") -> bool:
        """收尾整卷核验。

        返回 True 表示该运行绑定的目录仍是页面当前目录（完成提示与页面
        目录对应）；False 表示核验期间已被重扫换代，运行结论为过期。
        """
        rt = self.runtime(cat.volume)
        with rt.lock:
            run.processed = new_verified
            run.new_verified = new_verified
            run.ok = ok
            run.bad = bad
            run.body_bytes = body_bytes
            run.finished_at = time.time()
            run.error = error
            if error:
                run.status = RUN_ERROR
            elif run.status == RUN_STALE:
                pass  # 已由重扫标记过期
            elif rt.catalog is cat:
                run.status = RUN_DONE
            else:
                run.status = RUN_STALE
                run.superseded_by = rt.generation
            rt.last_run = run
            if rt.active_run is run:
                rt.active_run = None
            return run.status == RUN_DONE


def check_end_blocks(path: str) -> str | None:
    """结构检查：返回 None 表示结束块完整，否则返回原因描述。"""
    size = os.path.getsize(path)
    if size % BLOCK != 0:
        return f"段长 {size} 字节，不是 {BLOCK} 的整数倍"
    if size < BLOCK * END_BLOCKS:
        return "段长不足两个结束块"
    with open(path, "rb") as fh:
        fh.seek(size - BLOCK * END_BLOCKS)
        tail = fh.read(BLOCK * END_BLOCKS)
    if tail != NUL_TRAILER:
        return "末尾 1024 字节不是两个全零结束块"
    return None


def _read_member(tf: tarfile.TarFile, member: tarfile.TarInfo,
                 meter: ReadMeter | None) -> bytes:
    chunks = []
    f = tf.extractfile(member)
    if f is None:
        raise KeyError(member.name)
    while True:
        chunk = f.read(65536)
        if not chunk:
            break
        if meter is not None:
            meter.add(len(chunk))
        chunks.append(chunk)
    return b"".join(chunks)


def _read_json_member(tf: tarfile.TarFile, name: str,
                      meter: ReadMeter | None) -> dict:
    member = tf.getmember(name)
    return json.loads(_read_member(tf, member, meter).decode("utf-8"))


def _load_meta(seg: Segment) -> str | None:
    """扫描期读取 meta.json 填目录字段（不计入校验读量）。返回错误描述或 None。"""
    try:
        with tarfile.open(seg.path, mode="r:") as tf:
            meta = _read_json_member(tf, META_NAME, None)
    except KeyError:
        return f"段内缺少 {META_NAME}"
    except (tarfile.TarError, OSError, ValueError) as e:
        return f"无法按未压缩 tar 读取（{e}）"
    seg.backup_no = meta.get("backup_no")
    seg.kind = meta.get("kind")
    seg.baseline_no = meta.get("baseline_no")
    seg.baseline_sha256 = meta.get("baseline_sha256")
    seg.label = meta.get("label", "")
    return None


def scan_volume(volume: str, path: str) -> Catalog:
    """重建目录：逐段做结束块结构检查并读 meta.json。

    结构不合格（断尾等）的段直接标不可用；其余段列为待核验，
    清单与正文的核验留待整卷核验或按需核验。

    单段处理出现意外异常时把该段记为结构损坏，不中断整卷扫描；
    但目录本身无法列出（不存在/权限等）时异常向上抛出，
    由调用方决定保留旧目录并说明重扫失败原因。
    """
    cat = Catalog(volume, path)
    for fname in sorted(os.listdir(path)):
        if not fname.endswith(".tar"):
            continue
        fpath = os.path.join(path, fname)
        if not os.path.isfile(fpath):
            continue
        seg = Segment(name=fname, path=fpath, size=0)
        try:
            seg.size = os.path.getsize(fpath)
            meta_err = _load_meta(seg)          # 尽力读取元信息，便于定位同号基线
            tail_err = check_end_blocks(fpath)
            if tail_err is not None:
                seg.fail(R_TAIL, tail_err)
            elif meta_err is not None:
                seg.fail(R_MISSING, meta_err)
        except Exception as e:  # 单段异常不拖垮整卷目录重建
            seg.fail(R_STRUCT, f"扫描该段时出错（{type(e).__name__}: {e}）")
        cat.segments.append(seg)
    return cat


def verify_segment(seg: Segment, meter: ReadMeter) -> None:
    """核验单个段：结构 → 清单成员齐全 → 逐成员 SHA-256。结果写回 seg。"""
    if seg.status != PENDING:
        return
    tail_err = check_end_blocks(seg.path)
    if tail_err is not None:
        seg.fail(R_TAIL, tail_err)
        return
    try:
        tf = tarfile.open(seg.path, mode="r:")
    except (tarfile.TarError, OSError) as e:
        seg.fail(R_STRUCT, f"无法按未压缩 tar 打开（{e}）")
        return
    with tf:
        names = set(tf.getnames())
        missing_meta = [n for n in (META_NAME, MANIFEST_NAME) if n not in names]
        if missing_meta:
            seg.fail(R_MISSING, "段内缺少 " + "、".join(missing_meta))
            return
        try:
            meta = _read_json_member(tf, META_NAME, meter)
            manifest = _read_json_member(tf, MANIFEST_NAME, meter)
        except (KeyError, ValueError) as e:
            seg.fail(R_MISSING, f"元信息成员读取失败（{e}）")
            return
        files = manifest.get("files")
        if not isinstance(files, list):
            seg.fail(R_MISSING, "manifest.json 缺少 files 清单")
            return
        # 以段内 meta 为准回填目录字段
        seg.backup_no = meta.get("backup_no")
        seg.kind = meta.get("kind")
        seg.baseline_no = meta.get("baseline_no")
        seg.baseline_sha256 = meta.get("baseline_sha256")
        seg.label = meta.get("label", seg.label)
        seg.file_count = len(files)
        for entry in files:
            epath = entry.get("path", "")
            try:
                member = tf.getmember(epath)
            except KeyError:
                seg.fail(R_MISSING, f"清单登记的成员不存在: {epath}")
                return
            if not member.isreg():
                seg.fail(R_MISSING, f"清单成员不是普通文件: {epath}")
                return
            if member.size != entry.get("size"):
                seg.fail(R_DIGEST,
                         f"{epath} 长度 {member.size} 与清单登记 "
                         f"{entry.get('size')} 不符")
                return
            h = hashlib.sha256()
            f = tf.extractfile(member)
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                meter.add(len(chunk))
                h.update(chunk)
            if h.hexdigest() != entry.get("sha256"):
                seg.fail(R_DIGEST, f"{epath} 实际 SHA-256 与清单登记不符")
                return
        seg.digest = manifest_digest(files)
        seg.status = OK
        seg.reason = ""


def baseline_assessment(catalog: Catalog, diff_seg: Segment,
                        meter: ReadMeter) -> tuple[Segment | None, list[str]]:
    """为差异包寻找合格基线：编号存在 → 是全量 → 通过核验 → 摘要一致。

    需要时按需核验基线候选（读量计入传入 meter）。
    返回 (合格基线段或 None, 说明列表)。
    """
    notes: list[str] = []
    no = diff_seg.baseline_no
    if no is None:
        return None, ["差异包未登记基线备份号"]
    cands = catalog.by_backup_no(no)
    if not cands:
        return None, [f"卷内没有 {no} 号备份段，差异包登记的基线不存在"]
    fulls = [s for s in cands if s.kind == "full"]
    if not fulls:
        what = "、".join(f"{s.name}（{s.kind_label}）" for s in cands)
        return None, [f"{no} 号段不是全量备份（{what}），差异包不能互为基线"]
    if len(cands) > 1:
        notes.append(f"卷内存在 {len(cands)} 个 {no} 号段，按差异包登记的基线摘要逐一比对")
    for s in fulls:
        if s.status == PENDING:
            verify_segment(s, meter)
            notes.append(f"按需核验基线候选 {s.name}："
                         f"{'通过' if s.status == OK else '不通过（' + s.reason + '）'}")
    for s in fulls:
        if s.status == BAD:
            notes.append(f"{s.name}（{no} 号全量备份）未通过核验：{s.reason}")
    ok_fulls = [s for s in fulls if s.status == OK]
    matched = [s for s in ok_fulls if s.digest == diff_seg.baseline_sha256]
    if matched:
        matched.sort(key=lambda s: s.name)
        if len(matched) > 1:
            notes.append("多个同号基线摘要一致，取段名最小者")
        return matched[0], notes
    if ok_fulls:
        got = "；".join(f"{s.name} 实测 {short_digest(s.digest)}" for s in ok_fulls)
        notes.append(f"{no} 号全量备份摘要与差异包登记不符："
                     f"登记 {short_digest(diff_seg.baseline_sha256)}，{got}")
    elif not notes:
        notes.append(f"{no} 号全量备份均不可用")
    return None, notes


def evaluate_diff(catalog: Catalog, diff_seg: Segment,
                  meter: ReadMeter) -> dict:
    """查找页主流程：按需核验差异包 → 评估基线 → 决定是否开放下载。"""
    if diff_seg.status == PENDING:
        verify_segment(diff_seg, meter)
    result = {"seg": diff_seg, "baseline": None, "notes": [], "downloads": False}
    if diff_seg.status != OK:
        result["notes"].append(f"差异包自身未通过核验：{diff_seg.reason}")
        return result
    baseline, notes = baseline_assessment(catalog, diff_seg, meter)
    result["notes"].extend(notes)
    result["baseline"] = baseline
    result["downloads"] = baseline is not None
    return result


def list_volumes(root: str) -> list[dict]:
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if not os.path.isdir(p):
            continue
        segs = [f for f in os.listdir(p) if f.endswith(".tar")]
        out.append({"name": name, "segments": len(segs)})
    return out
