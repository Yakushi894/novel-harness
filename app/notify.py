"""Synology Chat（Incoming Webhook）への通知。未設定なら何もしない。"""
import os

import httpx

ENV_WEBHOOK = os.environ.get("CHAT_WEBHOOK_URL", "")


def webhook_url() -> str:
    try:
        import db
        return db.get_setting("chat_webhook_url", "") or ENV_WEBHOOK
    except Exception:
        return ENV_WEBHOOK


def _provider_suffix() -> str:
    """外部の接続先を使っている間は通知に接続先名を添える（#41 PR ②）。"""
    try:
        import providers
        return providers.notice_suffix()
    except Exception:
        return ""


def _body_says_failure(r) -> bool:
    """応答本文が JSON で success が false なら失敗とみなす。JSON でなければ判定しない。"""
    try:
        data = r.json()
    except Exception:
        return False
    return isinstance(data, dict) and data.get("success") is False


def notify(text: str) -> None:
    text = text + _provider_suffix()
    webhook = webhook_url()
    if not webhook:
        print(f"[notify:disabled] {text}", flush=True)
        return
    try:
        r = httpx.post(webhook, data={"payload": '{"text": ' + _json_str(text) + "}"},
                       timeout=15)
        if not r.is_success:
            # Synology Chat がエラーを返しても例外にはならないため、状態コードで失敗を判定する。
            # URL（トークン入り）はログに出さない
            print(f"[notify:error] HTTP {r.status_code} / {text}", flush=True)
        elif _body_says_failure(r):
            # Synology Chat は HTTP 200 でも本文が {"success": false} のことがある
            print(f"[notify:error] 応答が success: false / {text}", flush=True)
        else:
            print(f"[notify] {text}", flush=True)
    except Exception as e:  # 通知失敗で工程を止めない
        print(f"[notify:error] {e} / {text}", flush=True)


def _json_str(s: str) -> str:
    import json
    return json.dumps(s, ensure_ascii=False)
