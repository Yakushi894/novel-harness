"""Synology Chat（Incoming Webhook）への通知。未設定なら何もしない。"""
import os
from urllib.parse import urlsplit

import httpx

ENV_WEBHOOK = os.environ.get("CHAT_WEBHOOK_URL", "")


def is_valid_webhook_url(url: str) -> bool:
    """http:// か https:// で始まり、ホスト名がある URL か（#115）。"""
    url = (url or "").strip()
    if not url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parts = urlsplit(url)
        _ = parts.port  # 不正なポート番号は ValueError
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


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


def _body_failure_code(r):
    """応答本文が JSON で success が false なら (True, error.code)、そうでなければ (False, None)。

    JSON でなければ判定しない。error.code はログ用（URL やトークンは含まない）。
    """
    try:
        data = r.json()
    except ValueError:
        return False, None
    if not (isinstance(data, dict) and data.get("success") is False):
        return False, None
    err = data.get("error")
    code = err.get("code") if isinstance(err, dict) else None
    if isinstance(code, bool) or not isinstance(code, (int, str)):
        code = None
    return True, code


def _body_says_failure(r) -> bool:
    """応答本文が JSON で success が false なら失敗とみなす。JSON でなければ判定しない。"""
    return _body_failure_code(r)[0]


def notify(text: str) -> None:
    text = text + _provider_suffix()
    webhook = webhook_url()
    if not webhook:
        print(f"[notify:disabled] {text}", flush=True)
        return
    if not is_valid_webhook_url(webhook):
        # 以前に保存された値や環境変数が不正でも送らない。URL（トークン入り）は出さない
        print(f"[notify:error] Webhook URL の形式が不正です / {text}", flush=True)
        return
    try:
        r = httpx.post(webhook, data={"payload": '{"text": ' + _json_str(text) + "}"},
                       timeout=15)
        if not r.is_success:
            # Synology Chat がエラーを返しても例外にはならないため、状態コードで失敗を判定する。
            # URL（トークン入り）はログに出さない
            print(f"[notify:error] HTTP {r.status_code} / {text}", flush=True)
        elif (failure := _body_failure_code(r))[0]:
            # Synology Chat は HTTP 200 でも本文が {"success": false} のことがある
            code = f"（code={failure[1]}）" if failure[1] is not None else ""
            print(f"[notify:error] 応答が success: false{code} / {text}", flush=True)
        else:
            print(f"[notify] {text}", flush=True)
    except Exception as e:  # 通知失敗で工程を止めない
        print(f"[notify:error] {e} / {text}", flush=True)


def _json_str(s: str) -> str:
    import json
    return json.dumps(s, ensure_ascii=False)
