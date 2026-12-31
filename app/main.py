"""小説ハーネス司令塔：FastAPI + 簡易UI（AnythingLLM 風サイドバーレイアウト）。

ワークスペース＝物語（作品）単位。別の物語は別のワークスペースとして区切る。
設定は画面から変更して DB に保存する（Container Manager の GUI から起動しただけでも使える）。
"""
import asyncio
import hashlib
import hmac
import ipaddress
import os

from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError

import db
from urllib.parse import unquote, urlsplit
import llm
import pipeline
from pipeline import _active_jobs, enqueue  # 実体は pipeline 側（#16 段階4）

UI_TOKEN = os.environ.get("UI_TOKEN", "")
from contextlib import asynccontextmanager


@asynccontextmanager
async def _lifespan(_app):
    # 起動処理は従来の _startup のまま（#8：on_event から lifespan へ移行）
    _startup()
    yield


app = FastAPI(title="novel-harness", lifespan=_lifespan)


_VALIDATION_LABELS = {
    "number": "章番号",
    "num_chapters": "章数",
    "min_chars": "章の最低文字数",
    "level": "描写レベル",
    "fanfic": "二次創作",
    "web_search": "Web検索",
    "from_ch": "開始章",
    "to_ch": "終了章",
    "range_mode": "範囲指定の種類",
    "continuation": "続き読み込み",
    "title": "タイトル",
    "request": "欲しい内容",
    "settings": "設定資料",
    "mode": "モード",
    "kind": "工程",
    "term": "用語",
    "file": "ファイル",
    "source_file": "素材ファイル",
    "work_id": "作品ID",
    "chapter_id": "章ID",
    "artifact_id": "成果物ID",
    "job_id": "ジョブID",
    "outline": "概要",
    "notes": "補足",
    "token": "UIトークン",
}
_NUMBER_ERRORS = {"int_parsing", "int_type", "int_from_float", "float_parsing",
                  "float_type", "decimal_parsing", "decimal_type", "finite_number"}


def _validation_field_name(e) -> str:
    loc = list(e.get("loc") or ())
    if not loc:
        return ""
    # リストの添字ではなく、項目名を出す
    rest = [x for x in (loc[1:] or loc) if not isinstance(x, int)]
    raw = str(rest[-1] if rest else loc[-1])
    return _VALIDATION_LABELS.get(raw, raw)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    """フォームの入力が不正なとき、英語の JSON ではなく日本語の案内を出す（#116）。

    ブラウザの画面遷移には共通レイアウトの日本語ページ、画面内の fetch による
    フォーム送信には日本語の平文を返す。JSON を期待する要求は従来どおり JSON。
    """
    accept = request.headers.get("accept", "")
    content_type = request.headers.get("content-type", "").lower()
    wants_html = "text/html" in accept
    is_form = (content_type.startswith("application/x-www-form-urlencoded")
               or content_type.startswith("multipart/form-data"))
    if not wants_html and not (is_form and "application/json" not in accept):
        return await request_validation_exception_handler(request, exc)

    errors = exc.errors()
    fields = "、".join(dict.fromkeys(
        name for name in (_validation_field_name(e) for e in errors) if name))
    messages = ["送られた内容に、形式が正しくない項目があります。"]
    types = {e.get("type", "") for e in errors}
    if "missing" in types:
        messages.append("必須の項目を入力してください。")
    if types & _NUMBER_ERRORS:
        messages.append("数値の欄には数字を入れてください。")

    # ログイン前の画面では、作品一覧を含む共通レイアウトを出さない
    if not wants_html or not authed(request):
        text = "入力が正しくありません。" + "".join(messages)
        if fields:
            text += f"対象の項目：{fields}"
        return PlainTextResponse(text, status_code=422)

    detail = f"<p>対象の項目：{esc(fields)}</p>" if fields else ""
    body = ("<div class='card'>"
            + "".join(f"<p>{esc(m)}</p>" for m in messages)
            + detail
            + "<p><a href='javascript:history.back()'>前の画面に戻る</a> ／ <a href='/'>作品一覧へ</a></p>"
            "</div>")
    resp = page("入力が正しくありません", body)
    resp.status_code = 422
    return resp


from ui.helpers import (FLOW_STEPS, JOB_STATUS_STYLE, MIN_CHARS_CHOICES,
                        STAGE_LABEL, _chapter_jobs_html, _chapter_live_html,
                        _current_work_html, _display_stage, _fmt_ts,
                        _job_payload, _job_scope, _job_targets_chapter,
                        _PLAN_STATE_STYLE, _jobs_html, _num_row, _peek_text,
                        _plan_active_sections,
                        _plan_sections_html, _single_gen_html, _work_head_html,
                        _work_progress_text, fmt_dur, min_chars_options,
                        status_html, usage_html)




from ui.styles import CSS


from ui.layout import (PHASE_STATE_LABEL, _age_text, _ch_status_html,
                       _ch_status_label, _ch_status_style, _fmt_tps,
                       _loaded_model_html, _phase_text, _short_title,
                       _sidebar_status, esc, page, sidebar)






















# 章ステータスの日本語ラベルと色。サイドバー（暗い背景）と本文エリア
# （明るい背景）のどちらでも読める中間色に寄せている。










from ui.scripts import (FOLD_SCRIPT, POLL_SCRIPT, SIDEBAR_SCRIPT,
                            UX_SCRIPT)










# ログイン失敗時の固定遅延（#14：試行制限は IP 締め出しでなく遅延で行う）
LOGIN_FAIL_DELAY_SEC = 1.5


def _session_value():
    """Cookie に入れるセッション値（#14）：UI_TOKEN の HMAC 派生値（hex）。

    生トークンを Cookie に入れない。UI_TOKEN を変えると全セッションが失効する。
    """
    return hmac.new(UI_TOKEN.encode("utf-8"), b"nh-session",
                    hashlib.sha256).hexdigest()


def authed(request: Request) -> bool:
    if not UI_TOKEN:
        return True
    # Cookie 値は _session_value() の hex（#14）。旧形式（生トークンを quote
    # したもの）は受理しない。hex なので unquote は実質 no-op（#17 の形は維持）
    cookie = unquote(request.cookies.get("ui_token") or "")
    return hmac.compare_digest(cookie.encode("utf-8"),
                               _session_value().encode("utf-8"))


# CSRF 対策：状態を変えるメソッドは Origin（無ければ Referer）のホストが
# リクエストの Host と一致する場合だけ通す。LAN 内専用でも、利用者が開いた
# 外部の悪意あるページからの自動送信フォームで作品削除等が成立し得るため。
# ブラウザの POST は必ず Origin を送るので、ヘッダが無い場合（curl 等の
# ブラウザ以外）は通す。リバースプロキシ配下等でホストが一致しない正規の
# 経路は、環境変数 UI_ALLOWED_ORIGINS（カンマ区切りの完全なオリジン）で許可する。
_STATE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in
                   os.environ.get("UI_ALLOWED_ORIGINS", "").split(",") if o.strip()]


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True
    if origin.rstrip("/") in ALLOWED_ORIGINS:
        return True
    parts = urlsplit(origin)
    if parts.scheme and parts.netloc:
        # Referer はパス付きの完全な URL で来るため、scheme://netloc に
        # 正規化してから許可リストと照合する（#17）
        if f"{parts.scheme}://{parts.netloc}" in ALLOWED_ORIGINS:
            return True
    host = parts.netloc
    return bool(host) and host == (request.headers.get("host") or "")


# DNS リバインディング対策（#28）：UI_TOKEN が空（既定）のときは、Host ヘッダが
# 「IP アドレスの直書き」「localhost」「ドットを含まない名前（例：nas）」
# 「.local（mDNS）」「UI_ALLOWED_HOSTS に列挙した名前」のどれかである場合だけ通す。
# リバインディング攻撃では Host が攻撃者の公開ドメイン名になるため、設定なしで
# 防げる。Tailscale の MagicDNS 名・独自ドメイン・リバースプロキシ経由で使う
# 場合は UI_ALLOWED_HOSTS（カンマ区切りのホスト名。ポートは不要）に足す。
# UI_TOKEN を設定している場合は Cookie（SameSite=Lax）とセッション値で守られて
# いるため、この検査は行わない。
ALLOWED_HOSTS = {h.strip().lower().rstrip(".") for h in
                 os.environ.get("UI_ALLOWED_HOSTS", "").split(",") if h.strip()}


def _host_ok(request: Request) -> bool:
    if UI_TOKEN:
        return True
    raw = request.headers.get("host") or ""
    try:
        hostname = (urlsplit("//" + raw).hostname or "").rstrip(".")
    except ValueError:
        return False
    if not hostname:
        return False
    if hostname == "localhost" or "." not in hostname or hostname.endswith(".local"):
        return True
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    return hostname in ALLOWED_HOSTS


@app.middleware("http")
async def auth_mw(request: Request, call_next):
    if request.url.path != "/health" and not _host_ok(request):
        return PlainTextResponse(
            "Forbidden: host not allowed（このホスト名ではアクセスできません。"
            "IP アドレスで開くか、環境変数 UI_ALLOWED_HOSTS にホスト名を追加してください）",
            status_code=403)
    if request.method in _STATE_METHODS and not _origin_ok(request):
        return PlainTextResponse("Forbidden: origin mismatch", status_code=403)
    if request.url.path in ("/login", "/health") or authed(request):
        if (db.SCHEMA_TOO_NEW and request.method in _STATE_METHODS
                and request.url.path not in _READONLY_ALLOWED):
            return PlainTextResponse(_READONLY_MSG, status_code=409)
        return await call_next(request)
    return RedirectResponse("/login", status_code=303)


# DB がアプリより新しい版のときは「閲覧のみ」：書き込みの操作を止める（#12 の文言と挙動を一致）。
# ログインと、古いバックアップへ戻すための復元（新しい版の DB は検証で拒否される）だけ通す
_READONLY_ALLOWED = ("/login", "/restore")
_READONLY_MSG = ("DB がこのアプリより新しい版のため、閲覧のみで起動しています。"
                 "この操作はできません。アプリ（コンテナイメージ）を新しい版に更新してください。")


@app.get("/health")
def health():
    """生死確認（#13）：DB と生成ワーカーのどちらかが異常なら 503。

    loaded_model は情報として返すだけで ok の判定には使わない（推論サーバー
    不達でもアプリ自体は正常）。新版 DB 検知時はワーカーを意図的に起動
    しないため 503 になり、理由は schema_too_new で切り分けられる。
    """
    try:
        db_ok = db.one("SELECT 1") is not None
    except Exception:
        db_ok = False
    worker_ok = pipeline.worker_alive()
    ok = db_ok and worker_ok
    body = {"ok": ok, "db": db_ok, "worker": worker_ok,
            "schema_too_new": bool(getattr(db, "SCHEMA_TOO_NEW", False))}
    if ok:
        body.update({"loaded_model": llm.loaded_model(), "mock": llm.MOCK,
                     "base_url_set": bool(llm.base_url())})
    return JSONResponse(body, status_code=200 if ok else 503)


@app.get("/login")
def login_form(err: int = 0):
    msg = ("<p style='color:#b03a3a;font-weight:bold'>トークンが違います</p>"
           if err else "")
    return page("ログイン", msg + "<form method='post'><div class='row'>"
                "<label for='loginToken'>UIトークン</label> <input type='password' id='loginToken' name='token' placeholder='UIトークン'></div>"
                "<button>ログイン</button></form>")


@app.post("/login")
async def login(request: Request, token: str = Form("")):
    if UI_TOKEN and hmac.compare_digest(token.encode("utf-8"),
                                         UI_TOKEN.encode("utf-8")):
        resp = RedirectResponse("/", status_code=303)
        # Cookie には生トークンではなく HMAC 派生値を入れる（#14）。
        # Secure はプロキシが https を伝えてきたときだけ付ける
        secure = (request.headers.get("x-forwarded-proto") or "") == "https"
        resp.set_cookie("ui_token", _session_value(),
                        max_age=60 * 60 * 24 * 30, httponly=True, samesite="lax",
                        secure=secure)
        return resp
    if UI_TOKEN:
        # 失敗時だけ固定遅延を入れる（#14）。async の sleep なのでスレッド
        # プールは占有しない。成功応答は遅らせない
        await asyncio.sleep(LOGIN_FAIL_DELAY_SEC)
        return RedirectResponse("/login?err=1", status_code=303)
    return RedirectResponse("/", status_code=303)


from ui.scripts import DROP_SCRIPT_INDEX, DROP_SCRIPT_WORK


# 作品ページ：ドロップしたファイルをその作品の素材として即アップロードする。

# トップページ：ドロップしたファイルをワークスペース作成フォームにセットする。


from meta import APP_VERSION, DOCKERHUB_URL
from routers import downloads as _downloads_router
from routers import settings as _settings_router
from routers.downloads import _content_disposition, build_combined_text
app.include_router(_downloads_router.router)
app.include_router(_settings_router.router)




























# ジョブ種別の表示名は jobs_meta が正本（#8）。履歴専用の regen_state を
# 含む全種別を JOB_LABELS として使う
from jobs_meta import ALL_JOB_LABELS as JOB_LABELS














from jobs_meta import CHAPTER_JOB_LABELS, CHAPTER_JOB_KINDS




































































































# ---------- 設定画面（AnythingLLM 風：モデル/生成パラメータ/接続先） ----------



















from routers import artifacts as _artifacts_router
from routers import glossary as _glossary_router
from routers import live as _live_router
app.include_router(_glossary_router.router)
app.include_router(_artifacts_router.router)
app.include_router(_live_router.router)
from routers import works as _works_router
app.include_router(_works_router.router)
from routers import chapters as _chapters_router
app.include_router(_chapters_router.router)
from routers import popups as _popups_router  # 全画面ポップアップ（#41 PR ③）
app.include_router(_popups_router.router)
def _startup():
    db.init_db()
    if db.SCHEMA_TOO_NEW:
        # 新しい版の DB に古いコードで書き込まない（閲覧のみで起動する・#12）
        print("[novel-harness] DB が新しい版のため、移行処理とワーカーを"
              "起動しません（閲覧のみ）", flush=True)
        return
    pipeline.migrate_artifact_rows()  # 同一 path の旧行整理（#7・冪等）
    pipeline.migrate_reserved_sources()  # アプリが使う名前の素材を改名（#78・冪等）
    pipeline.fix_private_file_modes()  # v1.87 で 0600 になったファイルの救済（#19・一回限り）
    pipeline.ensure_alloc_v3()
    pipeline.start_worker()
