"""ページレイアウトとサイドバー（#16 段階2で main.py から分離）。

ui パッケージ内の依存は helpers → layout → core（db / llm）の
一方向のみ（layout は helpers を import しない）。
"""
import html
import json
import time as _time

from fastapi.responses import HTMLResponse

import db
import llm
import pipeline
import providers
from ui.scripts import POLL_SCRIPT, SIDEBAR_SCRIPT, UX_SCRIPT
from ui.styles import CSS


def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def _fmt_tps(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "―"
    return f"{f:,.0f}" if f >= 100 else f"{f:.1f}"


PHASE_STATE_LABEL = {"prefill": "読み込み中", "gen": "生成中", "wait": "応答待ち"}


def fmt_dur(sec) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}秒"
    if sec < 3600:
        return f"{sec // 60}分{sec % 60}秒"
    return f"{sec // 3600}時間{sec % 3600 // 60}分"


def _phase_text(work_id) -> str:
    """その作品の現在の処理フェーズ表示（例：第3章 本文を生成中・読み込み中（25秒））。"""
    label = db.get_live(f"live:phase:{work_id}", "")
    if not label:
        return ""
    state = PHASE_STATE_LABEL.get(db.get_live(f"live:phase_state:{work_id}", ""), "")
    elapsed = ""
    at = db.get_live(f"live:phase_at:{work_id}", "")
    if at:
        try:
            elapsed = f"（{fmt_dur(int(_time.time()) - int(float(at)))}）"
        except ValueError:
            pass
    return f"処理：{label}" + (f"・{state}" if state else "") + elapsed


def _loaded_model_html() -> str:
    """ロード中モデルの表示。推論サーバーに届かない場合は「接続が切れています」と出す。"""
    m = llm.loaded_model(nonblocking=True)
    if m is None:
        return "<span style='color:#e86a6a;font-weight:600'>接続が切れています</span>"
    if m == "":
        return "（モデル未ロード）"
    return esc(m)


def model_caption_html() -> str:
    """「ロード中モデル：…」の表示。外部の接続先を使っている間は「使用モデル：…」にする
    （外部にはモデルを「ロード」する考え方が無いため・#46）。ローカルは従来どおり。"""
    try:
        pid = providers.active_provider_id()
        if providers.is_external(pid):
            return "使用モデル：" + esc(providers.model_label(pid, providers.model(pid)))
    except Exception:
        pass
    return "ロード中モデル：" + _loaded_model_html()


def _age_text(age: int) -> str:
    if age < 120:
        return f"{age}秒前"
    if age < 3600:
        return f"{age // 60}分前"
    if age < 86400:
        return f"{age // 3600}時間前"
    return f"{age // 86400}日前"


def _sidebar_status() -> str:
    """サイドバー下部：直近の呼び出しのコンテキスト Fill と処理速度、生成中の逐次状態。
    最後の呼び出しから30分以上経ち、実行中のジョブも無い場合は、Fill と速度の
    数値（前回の残り）を現在値のように見せないため出さず、最終更新だけを出す。"""
    try:
        import time as _time
        pt = int(db.get_live("live:prompt_tokens", "") or 0)
        ct = int(db.get_live("live:completion_tokens", "") or 0)
        ctx = pipeline.ctx_window()
        fill = min(100, round((pt + ct) / ctx * 100)) if ctx and (pt + ct) else 0
        pre = db.get_live("live:prefill_tps", "")
        dec = db.get_live("live:decode_tps", "")
        html = "<div style='margin-top:.6em'>"
        run = db.one("SELECT work_id FROM jobs WHERE status='running' ORDER BY id LIMIT 1")
        if run:
            ph = _phase_text(run["work_id"])
            if ph:
                html += f"<div style='color:#7fd4a8;font-weight:600;margin-bottom:.3em'>{esc(ph)}</div>"
        last = 0.0
        for key in ("live:call_at", "live:at"):
            v = db.get_live(key, "")
            if v:
                try:
                    last = max(last, float(v))
                except ValueError:
                    pass
        age = max(0, int(_time.time() - last)) if last else None
        stale = run is None and (age is None or age >= 1800)
        slots = llm.slots_status(nonblocking=True)
        if slots is not None and slots.get("n_ctx"):
            used = int(slots.get("n_prompt_tokens") or 0)
            total = int(slots["n_ctx"])
            live_fill = min(100, round(used / total * 100)) if total else 0
            html += (
                f"<div>コンテキスト Fill：{live_fill}%（{used:,} / {total:,} tok）</div>"
                f"<div style='background:#333;height:6px;border-radius:3px;margin:.2em 0'>"
                f"<div style='background:#e8862e;height:6px;border-radius:3px;width:{live_fill}%'></div></div>")
        elif slots is not None:
            html += "<div>コンテキスト Fill：―（モデル未ロード）</div>"
        elif not stale:
            html += (
                f"<div>コンテキスト Fill：{fill}%（{(pt + ct):,} / {ctx:,} tok）</div>"
                f"<div style='background:#333;height:6px;border-radius:3px;margin:.2em 0'>"
                f"<div style='background:#e8862e;height:6px;border-radius:3px;width:{fill}%'></div></div>")
        if not stale:
            html += (
                f"<div>GPU プリフィル：{_fmt_tps(pre)} tok/s</div>"
                f"<div>GPU デコード：{_fmt_tps(dec)} tok/s</div>")
        at = db.get_live("live:at", "")
        if at and _time.time() - float(at) < 180 and db.get_live("live:label", ""):
            html += (
                f"<div style='margin-top:.4em;color:#e8b34b'>● 生成中：第{esc(db.get_live('live:chapter', ''))}章"
                f"（{esc(db.get_live('live:label', ''))}）<br>"
                f"本文 {int(db.get_live('live:body_chars', '') or 0):,}字 ／ "
                f"Think {int(db.get_live('live:think_chars', '') or 0):,}字</div>")
        if age is not None:
            html += f"<div class='muted'>最終更新：{_age_text(age)}</div>"
        return html + "</div>"
    except Exception:
        return ""


def _short_title(t, n=10):
    """サイドバー用の章タイトル短縮：n文字を超えたら先頭n文字＋「・・・・」にする。"""
    t = t or ""
    return t[:n] + "・・・・" if len(t) > n else t


CH_STATUS_JA = {
    "outlined": ("概要のみ", "#9099a3"),
    "generating": ("生成中", "#e09a26"),
    "generated": ("本文生成済み", "#35a45b"),
    "revising": ("修正中", "#3b8bd4"),
    "final": ("修正済み", "#35a45b"),
}


def _ch_status_label(status) -> str:
    return CH_STATUS_JA.get(status, (status, "#9099a3"))[0]


def _ch_status_style(status) -> str:
    color = CH_STATUS_JA.get(status, (status, "#9099a3"))[1]
    bold = "font-weight:700;" if status == "final" else ""
    return f"color:{color};{bold}"


def _ch_status_html(status) -> str:
    """章ステータスを「（日本語ラベル）」の色付き表示で返す。"""
    return (f"<span style='{_ch_status_style(status)}'>"
            f"（{esc(_ch_status_label(status))}）</span>")


def sidebar(current_id=None, chapters=None) -> str:
    try:
        works = db.q("SELECT * FROM works ORDER BY id DESC")
    except Exception:
        works = []
    items = ""
    for w in works:
        active = bool(current_id) and w["id"] == current_id
        cls = "ws-item active" if active else "ws-item"
        items += f"<a class='{cls}' href='/works/{w['id']}'>{esc(w['title'])}</a>"
        if active:
            # 選択中のワークスペースのときだけ、その下に章を出す。
            chs = chapters
            if chs is None:
                try:
                    chs = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number",
                               (w["id"],))
                except Exception:
                    chs = []
            for c in chs:
                items += (
                    f"<div class='ch-item'><a href='/chapters/{c['id']}' title='{esc(c['title'])}'>第{c['number']}章 {esc(_short_title(c['title']))}"
                    f"{_ch_status_html(c['status'])}</a>"
                    f"<form method='post' action='/chapters/{c['id']}/delete' "
                    "onsubmit=\"return confirm('この章を削除しますか？（本文・概要も消えます。実行中・待機中のジョブがある場合は削除できません）')\" style='margin:0'>"
                    "<button class='ch-del' title='この章を削除'>✕</button></form></div>")
    return (
        "<div class='sidebar'>"
        "<div class='brand'>📚 小説ハーネス"
        "<button type='button' class='side-toggle' id='side-toggle' title='サイドバーを折りたたむ'>◀</button></div>"
        "<a class='ws-item' href='/'>＋ 新規ワークスペース</a>"
        "<div class='side-sec'>ワークスペース</div>"
        + (items or "<div class='ws-item'>まだありません</div>")
        + "<div class='side-foot'>"
        f"<div>{model_caption_html()}</div>"
        + f"<div id='dyn-side'>{_sidebar_status()}</div>"
        + "<div style='margin-top:.4em'><a href='/glossary'>📖 用語DB</a> ｜ <a href='/settings'>⚙ 設定</a></div>"
        "</div></div>")


def page(title: str, body: str, current_id=None, chapters=None, refresh: bool = False,
         live_url: str = None) -> HTMLResponse:
    if db.SCHEMA_TOO_NEW:
        # DB がアプリより新しい版：画面にも常時警告を出す（#12。ログだけでは
        # NAS 運用で気づけないため）。ワーカーは _startup で起動しない
        body = (f"<div class='card' style='border-color:#c0392b;color:#c0392b'>"
                f"<b>DB がこのアプリより新しい版です</b>"
                f"（DB 版 {db.DB_VERSION}／アプリ版 {db.SCHEMA_VERSION}）。"
                "閲覧のみ可能で、生成ワーカーは停止しています（作成・編集・削除などの操作は受け付けません。"
                "古いバックアップからの復元だけは行えます）。"
                "アプリ（コンテナイメージ）を新しい版に更新してください。</div>") + body
    try:
        ext = providers.banner_text()
    except Exception:
        ext = ""
    if ext:
        # 外部の接続先を使っている間は全ページ上部に帯を出す（#41 PR ②）
        body = ("<div class='ext-banner' role='status' style='background:#7a1f1f;color:#fff;"
                "font-weight:700;padding:.5em .8em;border-radius:6px;margin:0 0 .8em'>"
                f"{esc(ext)}　<a href='/settings' style='color:#ffd9d9'>設定で変更</a></div>") + body
    if live_url:
        auto = POLL_SCRIPT.replace("__URL__", json.dumps(live_url))
    elif refresh:
        auto = "<script>setTimeout(function(){location.reload()},5000)</script>"
    else:
        # 逐次更新のないページでも、サイドバーの状態（処理・Fill・GPU・最終更新）だけは
        # 約10秒間隔で自動更新する。
        auto = SIDEBAR_SCRIPT
    return HTMLResponse(
        "<!DOCTYPE html><html lang='ja'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{esc(title)}</title><style>{CSS}</style></head><body>"
        f"<div class='layout'>{sidebar(current_id, chapters)}"
        f"<div class='main'><h1>{esc(title)}</h1>{body}</div></div>{auto}{UX_SCRIPT}"
        "<script src='/popups.js' defer></script></body></html>")


