"""逐次表示用 JSON のルータ（#16 段階4で main.py から分離）。"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse
import db
from ui.helpers import (_chapter_jobs_html, _chapter_live_html, _current_work_html, _jobs_html, _single_gen_html, _work_head_html)
from ui.layout import (_ch_status_label, _ch_status_style, _sidebar_status, sidebar)
from jobs_meta import (CHAPTER_JOB_KINDS)

router = APIRouter()


@router.get("/sidebar.json")
def sidebar_json():
    """サイドバーの状態フラグメントだけを返す（全ページ共通の約10秒間隔の自動更新用）。"""
    return JSONResponse({"regions": {"dyn-side": _sidebar_status()}})


@router.get("/works/{work_id}/live.json")
def work_live(work_id: int):
    """作品ページの非同期更新用。動的フラグメントだけを返し、ページ全体は再読み込みしない。
    ジョブが無くなったら reload=true を返し、クライアントが1回だけ再読み込みして確定表示にする。"""
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return JSONResponse({"stop": True})
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work_id,))
    jobs = db.q("SELECT * FROM jobs WHERE work_id=? ORDER BY id DESC LIMIT 10", (work_id,))
    active = any(j["status"] in ("queued", "running") for j in jobs)
    regions = {
        "dyn-head": _work_head_html(w),
        "dyn-jobs": _jobs_html(w, jobs),
        "dyn-side": _sidebar_status(),
        "dyn-current": _current_work_html(w),
    }
    if (w.get("mode") or "switch") == "single":
        regions["dyn-single"] = _single_gen_html(
            w, next((c for c in chapters if c["number"] >= 1), None))
    texts = {f"ch-status-{c['number']}": _ch_status_label(c["status"]) for c in chapters}
    styles = {f"ch-status-{c['number']}": _ch_status_style(c["status"]) for c in chapters}
    return JSONResponse({"reload": not active, "regions": regions, "texts": texts, "styles": styles})


@router.get("/chapters/{chapter_id}/live.json")
def chapter_live(chapter_id: int):
    """章ページの非同期更新用。生成中カードとジョブ・状態だけを返す。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return JSONResponse({"stop": True})
    w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
    _ph = ",".join("?" for _ in CHAPTER_JOB_KINDS)
    jobs = db.q(f"SELECT * FROM jobs WHERE work_id=? AND kind IN ({_ph}) "
                "ORDER BY id DESC LIMIT 5",
                (w["id"],) + CHAPTER_JOB_KINDS)
    active = (any(j["status"] in ("queued", "running") for j in jobs)
              or ch["status"] in ("generating", "revising"))
    by_id = {c["id"]: c for c in db.q("SELECT id, number FROM chapters WHERE work_id=?", (w["id"],))}
    regions = {
        "dyn-live": _chapter_live_html(w, ch),
        "dyn-jobs": _chapter_jobs_html(jobs, by_id),
        "dyn-side": _sidebar_status(),
    }
    return JSONResponse({"reload": not active, "regions": regions,
                         "texts": {"ch-status-self": _ch_status_label(ch["status"])},
                         "styles": {"ch-status-self": _ch_status_style(ch["status"])}})
