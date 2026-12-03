"""全画面ポップアップの受け渡し（#41 PR ③・統合仕様13）。"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

import popups

router = APIRouter()


@router.get("/popups.json")
def popups_json():
    return JSONResponse({"popups": popups.unread()}, headers={"Cache-Control": "no-store"})


@router.post("/popups/{popup_id}/ack")
def popups_ack(popup_id: str):
    return JSONResponse({"ok": popups.ack(popup_id)})


@router.get("/popups.js")
def popups_js():
    return Response(popups.POPUP_JS, media_type="application/javascript; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})
