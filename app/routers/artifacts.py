"""成果物のルータ（#16 段階4で main.py から分離）。"""
import os
import re
from fastapi import APIRouter
from fastapi.responses import RedirectResponse, PlainTextResponse
import db
import pipeline
from ui.helpers import (_fmt_ts)
from ui.layout import (esc, page)

router = APIRouter()


@router.post("/artifacts/{artifact_id}/delete")
def artifact_delete(artifact_id: int):
    a = db.one("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
    if a:
        pipeline.remove_work_file(a["path"])  # 作品フォルダ外は消さない（#26）
        db.run("DELETE FROM artifacts WHERE id=?", (artifact_id,))
        return RedirectResponse(f"/works/{a['work_id']}", status_code=303)
    return RedirectResponse("/", status_code=303)


@router.post("/artifacts/{artifact_id}/restore")
def artifact_restore(artifact_id: int):
    """前版バックアップ（kind='backup'）を本文（draft/final）へ復元する。

    復元先の現在の本文も save_artifact 側で自動バックアップされるため、
    復元自体も取り消せる。
    """
    a = db.one("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
    if not a or a["kind"] != "backup" or not a["chapter_id"]:
        return RedirectResponse("/", status_code=303)
    m = re.match(r"ch(\d+)_(draft|final)_", os.path.basename(a["path"]))
    if not m:
        return RedirectResponse(f"/artifacts/{artifact_id}", status_code=303)
    target = m.group(2)
    ch = db.one("SELECT * FROM chapters WHERE id=?", (a["chapter_id"],))
    w = db.one("SELECT * FROM works WHERE id=?", (a["work_id"],))
    if not ch or not w:
        return RedirectResponse("/", status_code=303)
    pipeline.save_artifact(w, ch, target, f"ch{ch['number']:03d}.txt",
                           pipeline.read_text(a["path"]))
    if target == "final":
        db.run("UPDATE chapters SET status='final' WHERE id=?", (ch["id"],))
    elif not pipeline.latest_artifact(w["id"], ch["id"], "final"):
        db.run("UPDATE chapters SET status='generated' WHERE id=?", (ch["id"],))
    return RedirectResponse(f"/chapters/{ch['id']}", status_code=303)


@router.get("/artifacts/{artifact_id}")
def artifact_view(artifact_id: int):
    a = db.one("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
    if not a:
        return PlainTextResponse("not found", status_code=404)
    if not pipeline.within_works(a["path"]):
        # 作品フォルダ外を指す行（細工した復元データ等）は表示しない（#26・Muse 案）
        return PlainTextResponse("not found（作品フォルダ外のパスです）", status_code=404)
    # 削除は2段構え：一覧には削除ボタンを置かず、この表示ページでのみ削除できる
    restore_btn = ""
    if a["kind"] == "backup" and a["chapter_id"] and re.match(r"ch\d+_(draft|final)_", os.path.basename(a["path"])):
        target = "2次修正（final）" if "_final_" in os.path.basename(a["path"]) else "1次出力（draft）"
        restore_btn = (
            f"<form method='post' action='/artifacts/{a['id']}/restore' style='display:inline' "
            f"onsubmit=\"return confirm('この前版を{target}へ復元しますか？（現在の本文も前版として残ります）')\">"
            f"<button>この版を{target}へ復元</button></form> ")
    head = (
        f"<div class='card'><b>{esc(a['kind'])} #{a['id']}</b>　作成：{_fmt_ts(a['created_at'])}"
        f"　{esc(a['path'])} "
        f"{restore_btn}"
        f"<form method='post' action='/artifacts/{a['id']}/delete' style='display:inline' "
        f"onsubmit=\"return confirm('この成果物を削除しますか？')\">"
        f"<button>この成果物を削除</button></form></div>")
    return page(f"{a['kind']} #{a['id']}", head + f"<pre>{esc(pipeline.read_text(a['path']))}</pre>")
