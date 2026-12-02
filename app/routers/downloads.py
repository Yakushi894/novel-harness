"""ダウンロード・書き出しのルータ（#16 段階4で main.py から分離）。"""
import os
from fastapi import APIRouter
from fastapi.responses import RedirectResponse, PlainTextResponse, Response
from urllib.parse import quote
import db
import pipeline

router = APIRouter()


def build_combined_text(w, include_draft):
    """まとめテキストの組み立て（#15）：(本文, 使用章数, 下書き章数) を返す。

    並びは [タイトル, 空行, 章見出し, 空行, 本文, 空行...] を改行で連結する
    従来形式そのまま。final を優先し、include_draft のときだけ final の無い
    章を下書きで補い、見出しに「（下書き）」を付ける。ダウンロード（既定）と
    フォルダ書き出しの両経路で共用し、仕様差は include_draft だけにする。
    """
    parts = [w["title"], ""]
    used = 0
    drafts = 0
    for ch in db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (w["id"],)):
        a = pipeline.latest_artifact(w["id"], ch["id"], "final")
        draft = False
        if not a and include_draft:
            a = pipeline.latest_artifact(w["id"], ch["id"], "draft")
            draft = bool(a)
        if a:
            parts.append(f"第{ch['number']}章　{ch['title']}" + ("（下書き）" if draft else ""))
            parts.append("")
            parts.append(pipeline.read_text(a["path"]))
            parts.append("")
            used += 1
            if draft:
                drafts += 1
    return "\n".join(parts), used, drafts


def _content_disposition(filename_ascii, filename_utf8):
    """Content-Disposition（#15）：ASCII の filename= に RFC 5987 の filename* を併記する。"""
    return (f'attachment; filename="{filename_ascii}"; '
            f"filename*=UTF-8''{quote(filename_utf8, safe='')}")


@router.post("/works/{work_id}/export_combined")
def work_export_combined(work_id: int):
    """まとめテキストを作品フォルダ直下の「まとめ.txt」に書き出す。

    フォルダ内ファイルの一覧を表示する PHP（ユーザーの既存環境）から
    そのまま開けるようにするための書き出し。final を優先し、無い章は
    下書き（draft）を「（下書き）」付きで含める。本文が1章も無い場合は
    書き出さずお知らせで戻る（ダウンロード側はタイトルだけの TXT を返す
    点が仕様差。#15 で DESIGN に明記）。
    """
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    body, used, _drafts = build_combined_text(w, include_draft=True)
    if not used:
        pipeline.add_notice(w, "書き出せる本文（final／下書き）がまだありません。")
        return RedirectResponse(f"/works/{work_id}", status_code=303)
    path = os.path.join(pipeline.work_dir(w["slug"]), "まとめ.txt")
    pipeline.write_text_atomic(path, body)
    pipeline.add_notice(w, f"まとめテキストを作品フォルダに書き出しました：{w['slug']}/まとめ.txt（全{used}章）。"
                           "フォルダ一覧の PHP から開けます。")
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.get("/works/{work_id}/download")
def work_download(work_id: int, draft: int = 0):
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    body, _used, _drafts = build_combined_text(w, include_draft=bool(draft))
    return Response(body, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             _content_disposition(f"{w['slug']}.txt", f"{w['title']}.txt")})


@router.get("/chapters/{chapter_id}/download")
def chapter_download(chapter_id: int):
    """章単位のダウンロード（#15）：final を優先し、無ければ下書きを返す。"""
    ch = db.one("SELECT * FROM chapters WHERE id=?", (chapter_id,))
    if not ch:
        return PlainTextResponse("not found", status_code=404)
    a = pipeline.latest_artifact(ch["work_id"], chapter_id, "final") or \
        pipeline.latest_artifact(ch["work_id"], chapter_id, "draft")
    if not a:
        return PlainTextResponse("not found", status_code=404)
    w = db.one("SELECT * FROM works WHERE id=?", (ch["work_id"],))
    return Response(pipeline.read_text(a["path"]), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             _content_disposition(f"{w['slug']}-ch{ch['number']:03d}.txt",
                                                  f"{w['title']}_第{ch['number']}章.txt")})
