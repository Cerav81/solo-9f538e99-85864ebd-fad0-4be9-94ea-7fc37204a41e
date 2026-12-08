"""磁带恢复台 Flask 页面。

路由：
  GET  /                              带卷列表 + 读量台账
  GET  /volume/<vol>                  目录重建页（段表、待验项、核验入口、世代/核验动态）
  POST /volume/<vol>/rescan           重新扫描整卷（成功则目录换代；失败保留旧目录与进度）
  POST /volume/<vol>/verify-all       整卷核验（读量计入"重建"，完成提示绑定目录世代）
  POST /volume/<vol>/verify/<seg>     单段按需核验（读量计入"重建"）
  GET  /volume/<vol>/verify-status    整卷核验运行状态 JSON（进度/过期/完成，供轮询与自测）
  GET  /volume/<vol>/lookup?no=N      按差异包编号查找（读量计入"查找"）
  GET  /volume/<vol>/download/<seg>    gated 下载（差异包须基线合格）
  POST /reset-reads                   读量台账清零

并发约定：目录按"世代"管理。整卷核验启动时绑定当前世代的 Catalog；
若核验读带期间另一值班员重扫，当前目录立即切换为新世代，旧核验收尾时
被标记为过期（stale），其完成提示明确指向旧世代，不会冒充当前页面
新目录的完成结论。重扫失败不切换目录，页面保留当时有效的目录与进度。
各卷状态互相独立，其他卷的查找/下载不受影响。
"""
from __future__ import annotations

import os
import re

from flask import (Flask, abort, flash, jsonify, redirect, render_template,
                   request, send_file, url_for)

import tapelib
from tapelib import LEDGER, ReadMeter

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "tape-recovery-dev-key")

TAPES_ROOT = os.environ.get(
    "TAPES_ROOT",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tapes")),
)

VOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 进程内按卷的目录世代 / 核验运行注册表（跨请求、跨线程共享）
REGISTRY = tapelib.CatalogRegistry()

# 兼容旧版模块级缓存视图：每次取目录时镜像当前世代目录，
# 便于外部脚本/自测沿用 web._catalogs[vol] / get_catalog(vol, rescan=True)。
_catalogs: dict[str, tapelib.Catalog] = {}


def resolve_volume_dir(vol: str) -> str:
    if not VOL_RE.match(vol):
        abort(404)
    return os.path.join(TAPES_ROOT, vol)


def volume_path(vol: str) -> str:
    """已知存在的带卷目录；名字非法或目录缺失时 404。"""
    path = resolve_volume_dir(vol)
    if not os.path.isdir(path):
        abort(404)
    return path


def get_catalog(vol: str, rescan: bool = False) -> tapelib.Catalog:
    """取当前有效目录；已建档则直接返回（即使底层目录临时不可见，
    内存中当时有效的目录与核验进度仍可继续展示/办理）。

    rescan=True 时强制重扫并切换到新世代（失败抛异常，由调用方处理）。
    """
    if rescan:
        cat, _superseded = REGISTRY.rescan(vol, volume_path(vol))
        _catalogs[vol] = cat
        return cat
    cached = REGISTRY.current(vol)
    if cached is not None:
        _catalogs[vol] = cached
        return cached
    cat = REGISTRY.ensure_scanned(vol, volume_path(vol))
    _catalogs[vol] = cat
    return cat


def build_volume_banner(rt: tapelib.VolumeRuntime) -> dict | None:
    """根据注册表状态构造目录页顶部的"核验动态"横幅。

    横幅与段表同源于 rt.catalog（页面当前目录）及其世代，保证
    整卷核验完成提示与页面显示的目录一一对应。
    """
    with rt.lock:
        cur_gen = rt.generation
        rescan_error = rt.last_rescan_error
        active = rt.active_run.snapshot() if rt.active_run is not None else None
        last = rt.last_run.snapshot() if rt.last_run is not None else None

    if rescan_error:
        return {
            "tone": "error",
            "title": "重新扫描失败，当前目录与核验进度已保留",
            "text": f"失败原因：{rescan_error}。页面仍展示第 {cur_gen} 代有效目录，"
                    f"已核验段状态不变，可排除问题后重新扫描。",
        }

    run = active or last
    if run is None:
        return None

    if run["status"] == tapelib.RUN_RUNNING:
        if run["generation"] == cur_gen:
            return {
                "tone": "running",
                "refresh": True,
                "title": f"第 {cur_gen} 代目录 · 整卷核验进行中",
                "text": f"已处理 {run['processed']}/{run['total']} 段，"
                        f"已读正文 {tapelib.human_bytes(run['body_bytes'])}；"
                        f"本页每 2 秒自动刷新。",
            }
        return {
            "tone": "stale",
            "refresh": True,
            "title": f"第 {run['generation']} 代核验仍在收尾，目录已切换至第 {cur_gen} 代",
            "text": "旧核验只针对旧目录，收尾后将标记为过期，其结论不会写入当前目录；"
                    "当前目录各段以本表状态为准。",
        }

    if run["status"] == tapelib.RUN_ERROR:
        return {
            "tone": "error",
            "title": "整卷核验中断",
            "text": f"核验过程中发生错误：{run['error'] or '未知错误'}。"
                    f"中断前已完成段的状态保留在第 {run['generation']} 代目录中。",
        }

    if run["status"] == tapelib.RUN_STALE or run["generation"] != cur_gen:
        counts = (f"该次核验新核验 {run['new_verified']} 段"
                  f"（旧目录全卷可用 {run['ok']} 段、不可用 {run['bad']} 段，"
                  f"正文读量 {tapelib.human_bytes(run['body_bytes'])}）")
        if run["status"] == tapelib.RUN_STALE:
            detail = (f"核验读带期间目录已重新扫描并切换为第 {cur_gen} 代，"
                      f"旧核验被标记为过期，结论未写入新目录。")
        else:
            detail = (f"该核验完成于第 {run['generation']} 代目录，随后目录已重新扫描"
                      f"切换为第 {cur_gen} 代；旧结论仅属于旧目录，不沿用到新目录。")
        return {
            "tone": "stale",
            "title": f"第 {run['generation']} 代目录的整卷核验与当前页面目录不对应（已过期）",
            "text": f"{counts}；{detail}下表为第 {cur_gen} 代目录的当前状态，请对新目录重新整卷核验。",
        }

    return {
        "tone": "done",
        "title": f"第 {cur_gen} 代目录 · 整卷核验完成",
        "text": f"本次新核验 {run['new_verified']} 段（正文读量 "
                f"{tapelib.human_bytes(run['body_bytes'])}，已计入重建读量）；"
                f"全卷可用 {run['ok']} 段、不可用 {run['bad']} 段。"
                f"本提示对应页面所示第 {cur_gen} 代目录。",
    }


@app.context_processor
def inject_reads():
    snap = LEDGER.snapshot()
    return {
        "reads": {p: tapelib.human_bytes(snap[p]) for p in tapelib.PHASES},
        "reads_raw": snap,
    }


@app.get("/")
def index():
    return render_template("index.html",
                           volumes=tapelib.list_volumes(TAPES_ROOT),
                           tapes_root=TAPES_ROOT)


@app.get("/volume/<vol>")
def volume(vol: str):
    cat = get_catalog(vol)
    rt = REGISTRY.runtime(vol)
    return render_template("volume.html", cat=cat, vol=vol,
                           banner=build_volume_banner(rt))


@app.post("/volume/<vol>/rescan")
def rescan(vol: str):
    if not VOL_RE.match(vol):
        abort(404)
    path = resolve_volume_dir(vol)
    rt = REGISTRY.runtime(vol)
    try:
        if not os.path.isdir(path):
            raise OSError(f"带卷目录不存在或不是目录：{path}")
        cat, superseded_gen = REGISTRY.rescan(vol, path)
    except Exception as e:  # 重扫失败：说明原因，保留当前目录与核验进度
        reason = f"{type(e).__name__}：{e}" if str(e) else type(e).__name__
        REGISTRY.record_rescan_error(vol, reason)
        flash(f"重新扫描 {vol} 失败：{reason}。已保留当前第 {rt.generation} 代有效目录"
              f"及其核验进度，可排除原因后重试。")
        return redirect(url_for("volume", vol=vol))

    _catalogs[vol] = cat
    note = ""
    if superseded_gen is not None and superseded_gen < cat.generation:
        note = f" 进行中的第 {superseded_gen} 代整卷核验已标记为过期，其结论不写入新目录。"
    flash(f"已重新扫描 {vol}，切换为第 {cat.generation} 代目录（共 {len(cat.segments)} 段）："
          f"新目录按原规则做结构检查并读取 meta，其余段列为待核验；"
          f"旧目录的核验结论不沿用到新目录。{note}")
    return redirect(url_for("volume", vol=vol))


@app.post("/volume/<vol>/verify-all")
def verify_all(vol: str):
    cat = get_catalog(vol)
    rt = REGISTRY.runtime(vol)
    if not rt.verify_lock.acquire(blocking=False):
        flash(f"{vol} 已有一次整卷核验正在读带，请等待其返回；"
              f"也可先重新扫描切换目录，进行中的旧核验会自动标记为过期。")
        return redirect(url_for("volume", vol=vol))
    try:
        pending = list(cat.pending)
        run = REGISTRY.begin_run(cat, len(pending))
        meter = ReadMeter()
        n = 0
        error = ""
        try:
            for seg in pending:
                tapelib.verify_segment(seg, meter)
                n += 1
                REGISTRY.update_run(run, n, meter.body_bytes)
            LEDGER.commit("rebuild", meter)
        except Exception as e:  # 单段核验之外的意外错误：入账已读量并如实报告
            error = f"{type(e).__name__}：{e}" if str(e) else type(e).__name__
            LEDGER.commit("rebuild", meter)
            ok = sum(1 for s in cat.segments if s.status == tapelib.OK)
            bad = sum(1 for s in cat.segments if s.status == tapelib.BAD)
            REGISTRY.finish_run(run, cat, n, ok, bad, meter.body_bytes, error=error)
            flash(f"整卷核验中断：{error}；中断前已核验段的状态保留在第 {cat.generation} 代目录。")
            return redirect(url_for("volume", vol=vol))

        ok = sum(1 for s in cat.segments if s.status == tapelib.OK)
        bad = sum(1 for s in cat.segments if s.status == tapelib.BAD)
        is_current = REGISTRY.finish_run(run, cat, n, ok, bad, meter.body_bytes)
        if is_current:
            flash(f"第 {cat.generation} 代目录整卷核验完成：本次新核验 {n} 段"
                  f"（正文读量 {tapelib.human_bytes(meter.body_bytes)}，已计入重建读量）；"
                  f"全卷可用 {ok} 段、不可用 {bad} 段。完成提示与页面所示第 "
                  f"{cat.generation} 代目录对应。")
        else:
            # 核验读带期间目录已被重扫：旧结论归属旧世代，绝不能报成新目录完成
            flash(f"整卷核验返回时，{vol} 的目录已被重新扫描并切换为第 {rt.generation} 代："
                  f"本次核验针对第 {run.generation} 代旧目录（新核验 {n} 段，"
                  f"旧目录全卷可用 {ok} 段、不可用 {bad} 段），结论仅属于旧目录，"
                  f"已标记为过期且未写入当前第 {rt.generation} 代目录。"
                  f"页面表格即新目录状态（段列为待验），请对新目录重新整卷核验。")
        return redirect(url_for("volume", vol=vol))
    finally:
        rt.verify_lock.release()


@app.post("/volume/<vol>/verify/<segname>")
def verify_one(vol: str, segname: str):
    cat = get_catalog(vol)
    seg = cat.by_name(segname)
    if seg is None:
        abort(404)
    meter = ReadMeter()
    tapelib.verify_segment(seg, meter)
    LEDGER.commit("rebuild", meter)
    rt = REGISTRY.runtime(vol)
    superseded = REGISTRY.current(vol) is not cat
    if seg.status == tapelib.OK:
        msg = f"{segname} 核验通过（正文读量 {tapelib.human_bytes(meter.body_bytes)}，" \
              f"已计入重建读量）。"
    else:
        msg = f"{segname} 不可用：{seg.reason}"
    if superseded:
        msg += (f" 注意：核验期间目录已重扫切换为第 {rt.generation} 代，"
                f"该结论属于第 {cat.generation} 代旧目录，未写入新目录。")
    flash(msg)
    return redirect(url_for("volume", vol=vol))


@app.get("/volume/<vol>/verify-status")
def verify_status(vol: str):
    if not VOL_RE.match(vol):
        abort(404)
    rt = REGISTRY.runtime(vol)
    with rt.lock:
        return jsonify({
            "volume": vol,
            "generation": rt.generation,
            "rescan_error": rt.last_rescan_error,
            "active": rt.active_run.snapshot() if rt.active_run is not None else None,
            "last": rt.last_run.snapshot() if rt.last_run is not None else None,
        })


@app.get("/volume/<vol>/lookup")
def lookup(vol: str):
    cat = get_catalog(vol)
    q = request.args.get("no", "").strip()
    results = None
    top_notes: list[str] = []
    if q:
        try:
            no = int(q)
        except ValueError:
            abort(400, "备份号必须是整数")
        meter = ReadMeter()
        matches = cat.by_backup_no(no)
        diffs = [s for s in matches if s.kind == "diff"]
        if not matches:
            top_notes.append(f"卷内没有 {no} 号段。")
        elif not diffs:
            kinds = "、".join(f"{s.name}（{s.kind_label}）" for s in matches)
            top_notes.append(f"{no} 号段是全量备份而非差异包（{kinds}），"
                             f"可在目录重建页核验后直接下载。")
        results = [tapelib.evaluate_diff(cat, s, meter) for s in diffs]
        LEDGER.commit("lookup", meter)
    return render_template("lookup.html", cat=cat, vol=vol, q=q,
                           results=results, top_notes=top_notes)


def _gate(vol: str, segname: str):
    """下载闸门：段须核验通过；差异包另须基线合格。返回 (seg, notes, ok)。"""
    cat = get_catalog(vol)
    seg = cat.by_name(segname)
    if seg is None:
        abort(404)
    meter = ReadMeter()
    notes: list[str] = []
    ok = True
    if seg.status == tapelib.PENDING:
        tapelib.verify_segment(seg, meter)
    if seg.status != tapelib.OK:
        ok = False
        notes.append(f"段未通过核验：{seg.reason}")
    elif seg.kind == "diff":
        baseline, bnotes = tapelib.baseline_assessment(cat, seg, meter)
        notes.extend(bnotes)
        if baseline is None:
            ok = False
            notes.append("缺少合格基线，差异包下载未开放。")
    LEDGER.commit("lookup", meter)
    return seg, notes, ok


@app.get("/volume/<vol>/download/<segname>")
def download(vol: str, segname: str):
    seg, notes, ok = _gate(vol, segname)
    if not ok:
        return render_template("denied.html", vol=vol, seg=seg,
                               notes=notes), 403
    return send_file(seg.path, as_attachment=True, download_name=seg.name)


@app.post("/reset-reads")
def reset_reads():
    LEDGER.reset()
    flash("校验读量台账已清零。")
    return redirect(request.referrer or url_for("index"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
