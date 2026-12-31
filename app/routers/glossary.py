"""用語集のルータ（#16 段階4で main.py から分離）。"""
from urllib.parse import quote

from fastapi import APIRouter, Form
from fastapi.responses import RedirectResponse, PlainTextResponse
import db
import pipeline
from ui.layout import (esc, page)

router = APIRouter()


@router.get("/glossary")
def glossary_index():
    rows = db.q("SELECT * FROM glossary ORDER BY term")
    items = "".join(
        f"<div class='card'><label><input type='checkbox' name='terms' value=\"{esc(r['term'])}\"> "
        f"<a href='/glossary/view?term={esc(quote(r['term'], safe=''))}'>"
        f"<b>{esc(r['term'])}</b></a></label></div>"
        for r in rows)
    if rows:
        items = (
            "<form method='post' action='/glossary/delete_selected' "
            "onsubmit=\"return confirm('選択した用語を削除しますか？（各作品の用語メモも一緒に消えます）')\">"
            + items
            + "<p><button style='background:#b03a3a;border-color:#b03a3a'>選択した用語を削除</button></p></form>"
            "<form method='post' action='/glossary/delete_all' "
            "onsubmit=\"return confirm('用語DBの全ての用語を削除しますか？（各作品の用語メモも一緒に消えます）')\">"
            "<p><button style='background:#b03a3a;border-color:#b03a3a'>全て削除</button></p></form>")
    else:
        items = "<p>まだ用語が登録されていません。</p>"
    return page("用語DB", "<p>検索して覚えた単語の意味はここに残ります。"
                "ワークスペースを削除しても消えません。同じ単語は2回目から検索に行かず、このメモを使います。</p>"
                "<p>作品で使われた用語メモは、その作品の生成コンテキストに毎回入ります。"
                "関係ない用語が増えたら、ここで削除してください（作品側の用語メモも一緒に消えます。再取得防止の記録は残るため、削除した用語がすぐ検索し直されることはありません）。</p>" + items)


@router.get("/glossary/view")
def glossary_view(term: str):
    row = db.one("SELECT * FROM glossary WHERE term=?", (term,))
    if not row:
        return PlainTextResponse("not found", status_code=404)
    return page(f"用語：{term}", f"<pre>{esc(row['memo'])}</pre>")


def _delete_glossary_terms(terms):
    """用語DBから消し、各作品の生成コンテキストに入っている用語メモ（成果物）も一緒に消す。

    メモの特定は pipeline.glossary_artifacts_for に任せる（ファイル名の完全一致＋
    旧名は先頭行で本人確認）。名前の似た別用語のメモを巻き込まない（#27）。
    """
    rows = db.q("SELECT * FROM artifacts WHERE kind='glossary'")
    for term in terms:
        db.run("DELETE FROM glossary WHERE term=?", (term,))
        for a in pipeline.glossary_artifacts_for(term, rows):
            pipeline.remove_work_file(a["path"])  # 作品フォルダ外は消さない（#26）
            db.run("DELETE FROM artifacts WHERE id=?", (a["id"],))


@router.post("/glossary/delete")
def glossary_delete(term: str = Form(...)):
    _delete_glossary_terms([term])
    return RedirectResponse("/glossary", status_code=303)


@router.post("/glossary/delete_selected")
def glossary_delete_selected(terms: list[str] = Form([])):
    _delete_glossary_terms([t for t in terms if t])
    return RedirectResponse("/glossary", status_code=303)


@router.post("/glossary/delete_all")
def glossary_delete_all():
    _delete_glossary_terms([r["term"] for r in db.q("SELECT term FROM glossary")])
    return RedirectResponse("/glossary", status_code=303)
