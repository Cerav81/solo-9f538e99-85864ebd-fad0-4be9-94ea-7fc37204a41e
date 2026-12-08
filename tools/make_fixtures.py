"""生成模拟带段：编号的未压缩 tar 文件，组成三卷。

  vol-a  规范卷：全量 + 差异，全部合格
  vol-b  故障卷：断尾（结束块不全）、缺件、摘要不符、基线缺失/非全量/同号自身
  vol-c  同号基线卷：两个 10 号全量段（内容不同），差异包凭登记的摘要区分；
          另有登记了不存在摘要的差异包（无合格基线）

用法：python3 make_fixtures.py [输出目录]   （默认 ../tapes，目录非空则拒绝，--force 覆盖）
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import tapelib  # noqa: E402  (复用段摘要算法，保证登记值与核验口径一致)

MTIME = 1700000000


def content(seed: str, n: int) -> bytes:
    """确定性伪随机正文，便于复现实测。"""
    out = bytearray()
    ctr = 0
    while len(out) < n:
        out += hashlib.sha256(f"{seed}:{ctr}".encode()).digest()
        ctr += 1
    return bytes(out[:n])


def _add(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = MTIME
    tf.addfile(info, io.BytesIO(data))


def build_segment(path: str, backup_no: int, kind: str,
                  payload: dict[str, bytes],
                  baseline_no: int | None = None,
                  baseline_sha256: str | None = None,
                  label: str = "", corrupt: str | None = None) -> str:
    """落盘一个段，返回段摘要（差异包登记基线时用）。

    corrupt:
      "truncate" 断尾：只保留一个结束块（结束块不全）
      "missing"  缺件：清单照登最后一个 payload 成员但不写入
      "digest"   摘要不符：第一个 payload 成员写入时翻转首字节
    """
    files_manifest = [
        {"path": f"payload/{name}",
         "sha256": hashlib.sha256(data).hexdigest(),
         "size": len(data)}
        for name, data in payload.items()
    ]
    manifest = {"files": files_manifest}
    meta = {
        "backup_no": backup_no,
        "kind": kind,
        "baseline_no": baseline_no,
        "baseline_sha256": baseline_sha256,
        "created": "2026-12-06T02:00:00Z",
        "label": label or f"{kind}-{backup_no}",
    }
    buf = io.BytesIO()
    tf = tarfile.open(fileobj=buf, mode="w")  # 未压缩
    _add(tf, tapelib.META_NAME,
         json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
    _add(tf, tapelib.MANIFEST_NAME,
         json.dumps(manifest, indent=2).encode("utf-8"))
    names = list(payload.items())
    for i, (name, data) in enumerate(names):
        if corrupt == "missing" and i == len(names) - 1:
            continue  # 清单照登，成员缺席
        if corrupt == "digest" and i == 0:
            data = bytes([data[0] ^ 0xFF]) + data[1:]
        _add(tf, f"payload/{name}", data)
    data_end = tf.offset  # close() 之前的写入位置 = 正文末尾（512 对齐）
    tf.close()            # close 会补两个零块并按 10240 填充
    raw = buf.getvalue()
    if corrupt == "truncate":
        raw = raw[:data_end + tapelib.BLOCK]  # 只留一个零块：结束块不全
    with open(path, "wb") as fh:
        fh.write(raw)
    return tapelib.manifest_digest(files_manifest)


def seg_name(seq: int) -> str:
    return f"seg-{seq:04d}.tar"


def build_all(root: str) -> None:
    # ---------- vol-a：规范卷 ----------
    va = os.path.join(root, "vol-a")
    os.makedirs(va)
    d1 = build_segment(os.path.join(va, seg_name(1)), 1, "full",
                       {"db/base.sql": content("a1-base", 4096),
                        "db/config.ini": content("a1-conf", 640)})
    build_segment(os.path.join(va, seg_name(2)), 2, "diff",
                  {"db/delta-0002.sql": content("a2-delta", 1536)},
                  baseline_no=1, baseline_sha256=d1)
    d3 = build_segment(os.path.join(va, seg_name(3)), 3, "full",
                       {"db/base.sql": content("a3-base", 5120)})
    build_segment(os.path.join(va, seg_name(4)), 4, "diff",
                  {"db/delta-0004.sql": content("a4-delta", 1024)},
                  baseline_no=3, baseline_sha256=d3)
    build_segment(os.path.join(va, seg_name(5)), 5, "diff",
                  {"db/delta-0005.sql": content("a5-delta", 2048),
                   "db/readme.txt": content("a5-note", 300)},
                  baseline_no=3, baseline_sha256=d3)

    # ---------- vol-b：故障卷 ----------
    vb = os.path.join(root, "vol-b")
    os.makedirs(vb)
    b1 = build_segment(os.path.join(vb, seg_name(1)), 1, "full",
                       {"db/base.sql": content("b1-base", 4096)})
    b2 = build_segment(os.path.join(vb, seg_name(2)), 2, "diff",
                       {"db/delta-0002.sql": content("b2-delta", 1536)},
                       baseline_no=1, baseline_sha256=b1)
    b3 = build_segment(os.path.join(vb, seg_name(3)), 3, "full",
                       {"db/base.sql": content("b3-base", 4096)},
                       corrupt="truncate")           # 断尾
    build_segment(os.path.join(vb, seg_name(4)), 4, "diff",
                  {"db/delta-0004.sql": content("b4-delta", 1024)},
                  baseline_no=3, baseline_sha256=b3)  # 基线断尾不可用
    build_segment(os.path.join(vb, seg_name(5)), 5, "full",
                       {"db/base.sql": content("b5-base", 2048),
                        "db/lost-file.dat": content("b5-lost", 1024)},
                       corrupt="missing")             # 缺件
    build_segment(os.path.join(vb, seg_name(6)), 6, "full",
                       {"db/base.sql": content("b6-base", 2048)},
                       corrupt="digest")              # 摘要不符
    build_segment(os.path.join(vb, seg_name(7)), 7, "diff",
                  {"db/delta-0007.sql": content("b7-delta", 1024)},
                  baseline_no=42, baseline_sha256="ab" * 32)  # 基线不存在
    # 8 号差异包的基线登记为 2 号——但 2 号本身是差异包
    build_segment(os.path.join(vb, seg_name(8)), 8, "diff",
                  {"db/delta-0008.sql": content("b8-delta", 1024)},
                  baseline_no=2, baseline_sha256=b2)
    # 9 号差异包的基线登记为 9 号——同号（自身）基线
    self_digest = "cd" * 32
    build_segment(os.path.join(vb, seg_name(9)), 9, "diff",
                  {"db/delta-0009.sql": content("b9-delta", 1024)},
                  baseline_no=9, baseline_sha256=self_digest)

    # ---------- vol-c：同号基线卷 ----------
    vc = os.path.join(root, "vol-c")
    os.makedirs(vc)
    da = build_segment(os.path.join(vc, seg_name(1)), 10, "full",
                       {"db/base.sql": content("c10A-base", 4096)},
                       label="full-10-A")
    db = build_segment(os.path.join(vc, seg_name(2)), 10, "full",
                       {"db/base.sql": content("c10B-base", 4096)},
                       label="full-10-B")              # 与 A 同号不同内容
    build_segment(os.path.join(vc, seg_name(3)), 11, "diff",
                  {"db/delta-0011.sql": content("c11-delta", 1536)},
                  baseline_no=10, baseline_sha256=db)   # 应命中 B（seg-0002）
    build_segment(os.path.join(vc, seg_name(4)), 12, "diff",
                  {"db/delta-0012.sql": content("c12-delta", 1536)},
                  baseline_no=10, baseline_sha256="ef" * 32)  # 摘要谁都不符
    build_segment(os.path.join(vc, seg_name(5)), 13, "diff",
                  {"db/delta-0013.sql": content("c13-delta", 1536)},
                  baseline_no=10, baseline_sha256=da)   # 应命中 A（seg-0001）


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    root = os.path.abspath(args[0]) if args else os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tapes"))
    if os.path.isdir(root) and os.listdir(root):
        if not force:
            print(f"带段库 {root} 非空，跳过生成（--force 可覆盖重建）。")
            return
        shutil.rmtree(root)
    os.makedirs(root, exist_ok=True)
    build_all(root)
    for vol in sorted(os.listdir(root)):
        segs = sorted(os.listdir(os.path.join(root, vol)))
        print(f"{vol}: {len(segs)} 段 -> {', '.join(segs)}")


if __name__ == "__main__":
    main()
