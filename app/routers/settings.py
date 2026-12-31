"""設定・バックアップ／復元のルータ（#16 段階4で main.py から分離）。"""
import os
import re
import shutil
from datetime import datetime
import sqlite3
import tempfile
import threading
import time
import zipfile
import httpx
from typing import List

from fastapi import APIRouter, Form, File, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, PlainTextResponse
from starlette.background import BackgroundTask
import db
import llm
import notify
import pipeline
import popups
import providers
import search
from ui.helpers import (_num_row)
from ui.layout import (esc, page)
from meta import APP_VERSION, DOCKERHUB_URL

router = APIRouter()

RESTORE_MAX_TOTAL = 8 * 1024 * 1024 * 1024  # 展開後サイズの上限（zip bomb 対策）


DOCKERHUB_SVG = (
    "<svg width='58' height='42' viewBox='0 0 58 42' xmlns='http://www.w3.org/2000/svg' "
    "role='img' aria-label='Docker Hub'><g fill='#2496ed'>"
    "<rect x='13' y='1' width='8' height='8' rx='1.5'/>"
    "<rect x='23' y='1' width='8' height='8' rx='1.5'/>"
    "<rect x='13' y='11' width='8' height='8' rx='1.5'/>"
    "<rect x='23' y='11' width='8' height='8' rx='1.5'/>"
    "<rect x='33' y='11' width='8' height='8' rx='1.5'/>"
    "<path d='M54 23c-.8 8.4-6.8 14-15 14H19C10.8 37 4.8 31.4 4 23h50z'/>"
    "<path d='M50 23c2.5-.6 4.4-2.2 5.4-4.6-2 .3-3.9-.3-5.2-1.6.3 2.2.3 4.2 0 6.2z'/>"
    "</g></svg>")

EXTERNAL_IDS = providers.OPENAI_COMPAT_IDS  # ("zai", "sakura", "compat")
CUSTOM_MODEL = "__custom__"
SETTINGS_ERRORS = {
    "sources": "「Web検索で調べる辞典」は1つ以上選んでください。辞典の選択は変更していません（ほかの設定は保存しました）。",
    "limits": "課金モデルを使うには、その接続先の「課金の上限」（呼び出し回数・出力トークン）の両方が必要です。接続先はローカルのままにしました（ほかの設定は保存しました）。",
    "consent": "選んだ外部の接続先への「外部送信に同意します」にチェックが必要です。接続先はローカルのままにしました（ほかの設定は保存しました）。",
    "keycleared_local": "ローカルの推論サーバーの URL を変えたため、保存済みの API キーを消しました（#44）。新しい接続先のキーが要る場合は入れ直してください。",
    "keycleared_zai": "Z.ai の接続先 URL を変えたため、保存済みの API キーを消しました（#44）。キーを入れ直してください。",
    "keycleared_sakura": "さくらの AI Engine の接続先 URL を変えたため、保存済みの API キーを消しました（#44）。キーを入れ直してください。",
    "keycleared_compat": "その他の OpenAI 互換 API の接続先 URL を変えたため、保存済みの API キーを消しました（#44）。キーを入れ直してください。",
    "compat_incomplete": "その他の OpenAI 互換 API を使うには、接続先 URL とモデルが必要です。接続先はローカルのままにしました（ほかの設定は保存しました）。",
    "webhook": "Synology Chat の Webhook URL は http:// か https:// で始まる URL だけ保存できます。Webhook URL は変更していません（ほかの設定は保存しました）。",
    "number": "数値の設定に使えない値がありました。Context Window と Max Tokens は1以上の整数、Temperature は0〜2、思考予算は0以上の整数で入れてください。その欄は変更していません（ほかの設定は保存しました）。",
    "url": "外部の接続先 URL は https:// で始まるものだけ保存できます（API キーを平文で送らないため）。URL は変更していません。",
}



def _effort_opts(key):
    cur = (db.get_setting(key, "") or "").strip().lower()
    out = f"<option value='' {'selected' if cur not in ('low', 'medium', 'high') else ''}>指定なし</option>"
    for v in ("low", "medium", "high"):
        out += f"<option value='{v}' {'selected' if cur == v else ''}>{v}</option>"
    return out


def _price_note(pid, m):
    if providers.is_free(pid, m["id"]):
        return ""
    if pid == "sakura":
        return "（従量課金プランでは課金対象）"
    pin, pout = m.get("price") or (None, None)
    if pin is None:
        return "（課金の可能性あり）"
    return (f"（課金：100万トークンあたり 入力 ${pin:.2f}／出力 ${pout:.2f}、"
            f"料金確認日 {providers.PRICING_CHECKED_ON}）")


def _model_select(pid, name, cur, allow_same=False):
    """モデルのリスト（無料には「（無料）」、課金には料金を併記）＋手入力欄。"""
    ids = providers.model_choices(pid)
    fetched = set(providers.fetched_models(pid))
    opts = ""
    if allow_same:
        opts += f"<option value='' {'selected' if not cur else ''}>通常のモデルと同じ</option>"
    for m in providers.MODELS.get(pid, []):
        sel = "selected" if m["id"] == cur else ""
        gone = "（取得した一覧に無し）" if fetched and m["id"] not in fetched else ""
        opts += (f"<option value='{esc(m['id'])}' {sel}>"
                 f"{esc(providers.model_label(pid, m['id']))}{esc(_price_note(pid, m))}{gone}</option>")
    for mid in ids[len(providers.MODELS.get(pid, [])):]:
        # 自動取得したがカタログに無いモデル：料金を確かめていないので課金の可能性ありとして出す
        sel = "selected" if mid == cur else ""
        note = "（自動取得・課金の可能性あり）" if providers.has_billing_guard(pid) else "（自動取得）"
        opts += (f"<option value='{esc(mid)}' {sel}>{esc(mid)}{note}</option>")
    custom = cur and cur not in ids
    custom_label = ("その他（手入力・課金の可能性あり）" if providers.has_billing_guard(pid)
                    else "その他（手入力）")
    opts += (f"<option value='{CUSTOM_MODEL}' {'selected' if custom else ''}>"
             f"{custom_label}</option>")
    return (f"<select name='{name}'>{opts}</select> "
            f"<input type='text' name='{name}_custom' maxlength='100' style='max-width:16em' "
            f"placeholder='手入力のモデル名' value=\"{esc(cur if custom else '')}\">")


def _models_status(pid):
    """自動取得したモデル一覧の状態（件数・取得日時・失敗理由）。"""
    at = providers.models_fetched_at(pid)
    err = db.get_setting(providers.pkey(pid, "models_error"), "")
    if at:
        txt = (f"モデル一覧：{len(providers.fetched_models(pid))} 件を自動取得済み"
               f"（{datetime.fromtimestamp(at).strftime('%Y-%m-%d %H:%M')}）。")
    else:
        txt = "モデル一覧：未取得（API キーを保存すると自動で取得します）。"
    if err:
        txt += f" 前回の取得は失敗：{err}"
    if not providers.has_billing_guard(pid):
        return esc(txt) + " 無料・有料の判定はしません。"
    return esc(txt) + " カタログに無いモデルは課金の可能性ありとして扱います。"


def _auto_refresh_models():
    """設定画面を開いたとき、控えが古い外部の接続先のモデル一覧を裏で取り直す（画面は待たせない）。"""
    now = time.time()
    for pid in EXTERNAL_IDS:
        if (providers.api_key(pid) and providers.models_stale(pid) and pid not in _REFRESHING
                and now - _LAST_TRY.get(pid, 0) >= _RETRY_AFTER):
            _REFRESHING.add(pid)
            _LAST_TRY[pid] = now  # 失敗が続いても、画面を開くたびに送らない

            def run(p=pid):
                try:
                    providers.refresh_models(p)
                except Exception:
                    pass
                finally:
                    _REFRESHING.discard(p)
            threading.Thread(target=run, daemon=True).start()


_REFRESHING = set()
_LAST_TRY = {}
_RETRY_AFTER = 600  # 秒


_SERVICE_LABELS = {"zai": "Z.ai（プリセット）", "sakura": "さくらの AI Engine（プリセット）",
                   "compat": "その他（URL を指定）"}


def _provider_card():
    """接続先の選択（ローカル／Z.ai／さくら）と外部の設定（#41 PR ②）。"""
    chosen = db.get_setting("llm_provider", "local") or "local"
    active = providers.active_provider_id()
    ext_chosen = chosen in EXTERNAL_IDS
    svc = chosen if ext_chosen else "zai"
    svc_opts = "".join(
        f"<option value='{pid}' {'selected' if pid == svc else ''}>"
        f"{esc(_SERVICE_LABELS[pid])}</option>" for pid in EXTERNAL_IDS)
    radios = (f"<label style='margin-right:1.2em'><input type='radio' name='llm_provider' value='local' "
              f"{'' if ext_chosen else 'checked'}> {esc(providers.PROVIDERS['local']['label'])}</label>"
              f"<label style='margin-right:.6em'><input type='radio' name='llm_provider' value='openai' "
              f"{'checked' if ext_chosen else ''}> OpenAI 互換 API</label>"
              f"<select name='openai_service' id='openai-service'>{svc_opts}</select>")
    blocks = ""
    for pid in EXTERNAL_IDS:
        spec = providers.PROVIDERS[pid]
        has_key = bool(providers.api_key(pid))
        extra = ""
        if pid == "zai":
            on = db.get_setting(providers.pkey(pid, "thinking"), "1") != "0"
            extra = (f"<div class='row'><label class='switch'><input type='checkbox' name='zai_thinking' "
                     f"value='1' {'checked' if on else ''}><span class='sl'></span></label>"
                     "思考を使う（OFF にすると、思考を止められるモデル（GLM-4.5-Flash）だけ思考なしで送ります。"
                     "GLM-4.7-Flash などは思考を止められません）</div>"
                     "<div class='row'>混雑時の再試行：回数 "
                     f"<input type='text' name='zai_congestion_max' value='{providers.congestion_retry_max(pid)}' style='width:4em'>"
                     "　間隔（秒） "
                     f"<input type='text' name='zai_congestion_wait' value='{providers.congestion_wait(pid)}' style='width:4em'>"
                     "（混雑（429）や最初の応答のタイムアウトのとき、この間隔で再試行します。"
                     "使い切ったら GLM-4.7-Flash → GLM-4.5-Flash（どちらも無料）にフォールバックし、"
                     "全画面のポップアップで知らせます。既定は5回・15秒）</div>")
        elif pid == "compat":
            extra = ("<p class='muted'>OpenRouter・OpenAI・自前の vLLM など、OpenAI 互換の "
                     "/chat/completions と /models を持つ接続先に使えます（URL は https:// のみ）。</p>"
                     "<p style='color:#e8a33a'><b>この接続先には、無料・有料の判定も課金の上限（課金ガード）も"
                     "ありません。</b>どのモデルも「（無料）」「課金」の表示をせず、送信回数・トークンの上限で"
                     "止めることもしません。料金と利用上限は、接続先のサービス側で確認・設定してください。</p>")
        else:
            plan = providers.sakura_plan()
            extra = ("<div class='row'>契約プラン <select name='sakura_plan'>"
                     f"<option value='free' {'selected' if plan == 'free' else ''}>無償プラン（月3,000リクエストまで）</option>"
                     f"<option value='paid' {'selected' if plan == 'paid' else ''}>従量課金プラン</option>"
                     "</select>（「（無料）」の表示はプランで決まります。分からなければ従量課金のままにしてください）</div>")
        url_hint = (f"空欄なら既定：{spec['base_url']}" if spec['base_url']
                    else "必須。例：https://openrouter.ai/api/v1")
        blocks += f"""
        <fieldset class='svc-block' data-svc='{pid}' style='margin:.6em 0;border:1px solid #444;border-radius:6px;padding:.4em .8em'>
        <legend>OpenAI 互換 API：{esc(_SERVICE_LABELS[pid])}</legend>
        <div class='row'>接続先URL（{esc(url_hint)}）<input type='text' name='{pid}_base_url' value="{esc(db.get_setting(providers.pkey(pid, 'base_url'), ''))}" placeholder="{esc(spec['base_url'] or 'https://')}"></div>
        <div class='row'>APIキー（{'設定済み' if has_key else '未設定'}／空欄なら変更しません。キーは画面に再表示せず、バックアップにも含めません）<input type='password' name='{pid}_api_key' value='' autocomplete='new-password'></div>
        <div class='row'>モデル {_model_select(pid, pid + '_model', db.get_setting(providers.pkey(pid, 'model'), '') or providers.default_model(pid))}</div>
        <div class='row'>2次修正用モデル {_model_select(pid, pid + '_revise_model', db.get_setting(providers.pkey(pid, 'revise_model'), ''), allow_same=True)}</div>
        <div class='row muted'>{_models_status(pid)}
        <button type='submit' name='models_refresh' value='{pid}'>保存してモデル一覧を取得</button></div>
        {extra}
        {_limits_row(pid) if providers.has_billing_guard(pid) else ''}
        <div class='row'><label><input type='checkbox' name='{pid}_consent' value='1' {'checked' if providers.has_consent(pid) else ''}>
        <b>{esc(spec['label'])}への外部送信に同意します</b>（{esc(spec['label'])}を選んで保存するときは必須。外すと同意を取り消します）</label></div>
        </fieldset>"""
    now = (f"<b style='color:#e86a6a'>{esc(providers.banner_text())}</b>"
           if providers.is_external(active) else "ローカル LLM（XeStrata）")
    return f"""
    <div class='card'><h2>接続先の選択</h2>
    <p>現在の接続先：{now}</p>
    <div class='row'>{radios}</div>
    <p class='muted'>既定はローカルです。OpenAI 互換 API（Z.ai・さくらの AI Engine・その他）を選ぶと、作品の設定・資料・本文を含むプロンプトがインターネット上の接続先へ送られます。</p>
    <p class='muted'>接続先・モデルの変更は、実行中のジョブには効かず、次のジョブから効きます（同意の取り消しだけは、実行中のジョブにも直ちに効き、外部への送信を止めます）。</p>
    {blocks}
    <script>(function(){{
      var sel=document.getElementById('openai-service');
      if(!sel) return;
      function show(){{
        document.querySelectorAll('.svc-block').forEach(function(f){{
          f.style.display = (f.getAttribute('data-svc')===sel.value) ? '' : 'none';
        }});
      }}
      sel.addEventListener('change', function(){{
        show();
        var r=document.querySelector("input[name=llm_provider][value=openai]");
        if(r) r.checked=true;
      }});
      show();
    }})();</script>
    <p class='muted'>同意は接続先ごとに記録します（Z.ai に同意しても、さくらへの送信には別に同意が要ります）。外部の間は全ページ上部に「外部送信中」の帯が出ます。</p>
    </div>"""


def _search_sources_html():
    """Web検索で調べる辞典のチェック欄（#51）。未設定なら全部 ON。"""
    on = search.enabled_sources()
    boxes = "".join(
        f"<label style='display:block;margin-left:1.5em'><input type='checkbox' name='search_source' "
        f"value='{sid}' {'checked' if sid in on else ''}> {esc(label)}</label>"
        for sid, label in search.SOURCES)
    return ("<input type='hidden' name='search_sources_form' value='1'>"
            "<div class='row'>Web検索で調べる辞典（チェックしたものだけ使います。"
            "ピクシブ百科事典・ニコニコ大百科は検索結果の抜粋だけを使い、出典を付けます）"
            f"{boxes}</div>")


def _webhook_status():
    """Webhook URL の状態だけを返す（URL そのものは出さない・#45）。"""
    saved = db.get_setting("chat_webhook_url", "")
    if saved:
        if not notify.is_valid_webhook_url(saved):
            return "保存済みの URL の形式が不正です（通知は送信されません。正しい URL を入れ直すか、削除してください）"
        return "設定済み"
    if notify.ENV_WEBHOOK:
        if not notify.is_valid_webhook_url(notify.ENV_WEBHOOK):
            return "環境変数 CHAT_WEBHOOK_URL の形式が不正です（通知は送信されません）"
        return "環境変数で設定済み"
    return "未設定"


def _limits_row(pid):
    """課金の上限の入力欄（#41 ④）。課金モデルを使う設定で保存するには両方とも必須。"""
    lim = providers.billing_limits(pid)
    lc, lt = (str(lim[0]), str(lim[1])) if lim else ("", "")
    what = ("課金モデル（料金表で無料と確かめていないモデル・手入力のモデル）を使うとき" if pid == "zai"
            else "従量課金プランで使うとき")
    return ("<div class='row'>課金の上限（" + esc(what) + "は必須。どちらかに達したら送信を止めます）："
            f"呼び出し回数 <input type='text' name='{pid}_limit_calls' value='{esc(lc)}' style='width:6em'> 回　"
            f"出力トークン <input type='text' name='{pid}_limit_out_tokens' value='{esc(lt)}' style='width:9em'>"
            "（使用量は下の「課金の使用量」で確認・リセットできます）</div>")


def _usage_card():
    """課金の使用量（送信した回数・出力トークン）とリセット、さくらの今月の送信回数（#41 ④）。"""
    rows = ""
    for pid in EXTERNAL_IDS:
        if not providers.has_billing_guard(pid):
            continue  # その他の OpenAI 互換 API は数えない（課金ガードなし）
        calls, tokens = providers.billing_usage(pid)
        lim = providers.billing_limits(pid)
        lim_txt = f"（上限 {lim[0]:,} 回／{lim[1]:,} トークン）" if lim else "（上限：未設定）"
        rows += (f"<p><b>{esc(providers.PROVIDERS[pid]['label'])}</b>：課金モデルへの送信 {calls:,} 回・"
                 f"出力 {tokens:,} トークン{lim_txt} "
                 f"<form method='post' action='/settings/usage/{pid}/reset' style='display:inline' "
                 f"onsubmit=\"return confirm('{esc(providers.PROVIDERS[pid]['label'])} の課金の使用量を0に戻しますか？')\">"
                 "<button>使用量をリセット</button></form></p>")
    rows += (f"<p>さくらの AI Engine：今月の送信 {providers.sakura_month_calls():,}／"
             f"{providers.SAKURA_FREE_MONTHLY:,}（無償枠の目安。アプリからの送信分だけを数えます。"
             f"無償プランでは {providers.SAKURA_WARN_AT:,} 回でポップアップで知らせます）</p>")
    return ("<div class='card'><h2>課金の使用量</h2>"
            "<p class='muted'>課金モデルだけを数えます（無料モデル・ローカル・さくらの無償プラン・その他の OpenAI 互換 API は数えません）。"
            "再試行やフォールバックで送り直した分も1回と数え、出力トークンは応答の usage、"
            "取れない場合は受信した文字数から多めに見積もります。</p>" + rows + "</div>")


def _test_card():
    forms = ""
    for pid in EXTERNAL_IDS:
        how = ("無料モデルに固定の短い文を1回だけ送ります（max_tokens 16）" if pid == "zai"
               else "モデル一覧（/models）を取得します（生成はしないので課金・無償枠を消費しません）")
        forms += (f"<form method='post' action='/settings/test/{pid}' style='display:inline-block;margin-right:1em'>"
                  f"<button>{esc(providers.PROVIDERS[pid]['label'])} の接続テスト</button></form>"
                  f"<span class='muted'>{esc(how)}</span><br>")
    return ("<div class='card'><h2>外部の接続テスト</h2>"
            "<p>保存済みの URL・API キーで接続を確かめます（先に保存してください）。</p>"
            f"{forms}</div>")


@router.get("/settings")
def settings_form(err: str = ""):
    _auto_refresh_models()
    cur_url = db.get_setting("strata_base_url", "") or llm.ENV_BASE_URL
    has_key = bool(db.get_setting("strata_api_key", "") or llm.ENV_API_KEY)
    loaded = llm.loaded_model(nonblocking=True)
    if llm.MOCK:
        conn = "モックモード"
    elif providers.external_active():
        conn = "外部の接続先を使用中のため、ローカルは使っていません"
    elif loaded is None:
        conn = "接続が切れています（URL未設定、またはサーバーに届いていません）"
    elif loaded == "":
        conn = "接続OK（モデル未ロード）"
    else:
        conn = "接続OK（ロード中モデル：" + esc(loaded) + "）"
    def _ctx_opts(cur):
        presets = [65536, 131072, 262144, 524288]
        if cur not in presets:
            presets.append(cur)
        return "".join(
            f"<option value='{v}' {'selected' if v == cur else ''}>{v // 1024}k（{v}）</option>"
            for v in sorted(presets))

    ctx_opts = _ctx_opts(pipeline.ctx_window())
    ctx_rev_opts = _ctx_opts(pipeline.ctx_window_revise())
    err_html = ""
    msgs = [SETTINGS_ERRORS[e] for e in dict.fromkeys((err or "").split(",")) if e in SETTINGS_ERRORS]
    if msgs:
        # 保存できなかった・消した項目があるので、送信時に控えた「保存しました」トーストは出さない
        err_html = ("<script>try{sessionStorage.removeItem('nh:toast')}catch(e){}</script>"
                    "<div class='card' style='border-color:#c0392b;color:#e86a6a;font-weight:bold'>"
                    + "<br>".join(esc(m) for m in msgs) + "</div>")
    body = err_html + f"""
    <script>window.HAlloc=window.HAlloc||function(){{}};window.HCheck=window.HCheck||function(){{}};window.HRev=window.HRev||function(){{}};</script>
    <form method='post' action='/settings' data-toast='設定を保存しました'>
    {_provider_card()}
    <div class='card'><h2>接続先（ローカルの推論サーバー）</h2>
    <p>状態：{conn}</p>
    <div class='row'>接続先URL（XeStrata の OpenAI 互換API）<input type='text' name='strata_base_url' value="{esc(cur_url)}" placeholder='http://192.168.1.10:8080'></div>
    <div class='row'>APIキー（{'設定済み' if has_key else '未設定'}／空欄なら変更しません。LAN 内でキー不要な場合は空のままでOK）<input type='password' name='strata_api_key' value=''></div>
    <div class='row'>2次修正モデルの目印（ロード中モデルIDに含まれる文字列。空欄なら「1次出力と違うモデルへの変更」で判定）<input type='text' name='revise_model_hint' value="{esc(db.get_setting('revise_model_hint', ''))}" placeholder='例：q4'></div>
    <div class='row'>Synology Chat Webhook URL（{_webhook_status()}／空欄なら変更しません。URL には通知用のトークンが含まれるため、画面に再表示せず、バックアップにも含めません。未設定なら通知はコンテナのログのみ）<input type='password' name='chat_webhook_url' value='' autocomplete='off'>
    <label><input type='checkbox' name='chat_webhook_clear' value='1'> 保存済みの URL を消す</label></div>
    </div>
    <div class='card'><h2>モデル / 生成パラメータ</h2>
    <p style='color:#e5484d;font-weight:bold;margin:.3em 0'>※ 値を変更しても、保存を押すまで変更されません（画面の数値はプレビューです）。</p>
    <div id='tokenOverTop' style='color:#e5484d;font-weight:bold'></div>
    <div class='row'>Context Window（トークン）<select name='ctx_window' onchange='HAlloc()' oninput='HAlloc()'>{ctx_opts}</select> プロンプトに載せる文脈量の目安に使います（実際の上限はサーバー側の最大コンテキストです）。<b>変更すると、その場で下の各 Max Tokens が比率に応じて再配置されます</b>（各工程は別スレッド実行のため、合計ではなく工程ごとに再配置します。手動調整した値も再配置で上書きされます）</div>
    <div class='row'>Context Window（2次修正用）<select name='ctx_window_revise' onchange='HRev()' oninput='HRev()'>{ctx_rev_opts}</select><span id='reviseAlloc' style='font-weight:bold'></span> 2次修正はモデルが変わる前提なので、大きめのモデルに合わせて最大にしておくのが既定です。モデル変更時の2次修正では、この値の<b>80%</b>を Max Tokens に自動設定します。モデルが変わらない場合（スレッドモード等）は、通常の Context Window の80%を使います</div>
    {_num_row('Max Tokens：概要生成', 'max_tokens_outline', pipeline.max_tokens('max_tokens_outline', 'MAX_TOKENS_OUTLINE', 16384), '章概要作成（全体概要・章ごとの概要・修正概要・展開計画）の枠です。別スレッド実行でウィンドウの90%まで使います')}
    {_num_row('Max Tokens：生成指示書・文書解析', 'max_tokens_design', pipeline.design_max_tokens(), '初期読み込み（文書解析）と生成指示書の枠です。文書解析は出力が長くなりがちです（実測で約17,000トークン）。表示値は実行値です')}
    <div class='row'><label class='switch'><input type='checkbox' name='design_no_truncate' value='1' {'checked' if db.get_setting('design_no_truncate', '1') != '0' else ''}><span class='sl'></span></label>生成指示書・文書解析の打ち切り防止（ONなら Context Window の90%まで使い、実際の上限はサーバー側がプロンプト分を差し引いて自動調整します。OFFなら上の入力値が上限）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='loop_detect' value='1' {'checked' if db.get_setting('loop_detect', '1') != '0' else ''}><span class='sl'></span></label>ループ検出（ONなら、同じ文やフレーズが異常に繰り返される生成を自動で止めます。「よし、今日もがんばろう」のような決め台詞の繰り返しで誤って止まる場合はOFFにしてください）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='loop_body_only' value='1' {'checked' if db.get_setting('loop_body_only', '0') == '1' else ''}><span class='sl'></span></label>ループ検出は本文のみに適用（ONなら、状態シート・概要・計画などの構造化出力では検出しません。対象は本文生成・続き書き・2次修正だけになります）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='drop_source_after_analysis' value='1' {'checked' if db.get_setting('drop_source_after_analysis', '0') == '1' else ''}><span class='sl'></span></label>続き物で、解析後は展開計画と2次修正の入力から既存文書の全文を外す（既定OFF。初期文書解析の結果があるときだけ外します。#97 D）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='parser_retry' value='1' {'checked' if db.get_setting('parser_retry', '1') != '0' else ''}><span class='sl'></span></label>概要・展開計画の形式崩れを自動で再試行（ONなら、章概要や展開計画の形式が崩れて読み取れなかったときに、形式を指定して最大2回まで自動で生成し直します。回復系の呼び出しは不足分の補完と合わせて1ジョブ3回までです）</div>
    {_num_row('用語チェック：1回に調べる語の上限', 'term_check_max', pipeline.term_check_max(), '工程の開始時と手動の用語チェックで、1回に Web検索する語の上限です（1〜20、既定5）')}
    {_num_row('通信断リトライ：最大回数', 'llm_retry_max', llm.retry_max(), '推論サーバーとの一時的な通信断（接続失敗・途中切断・502/503/504）でジョブを即失敗にせず、自動で再試行する最大回数です。0で無効。タイムアウトとループ検出は再試行しません')}
    {_num_row('通信断リトライ：待ち秒（1回目）', 'llm_retry_wait_1', llm.retry_wait(1), '1回目の再試行までの待ち時間（秒）。推論サーバーの再起動やモデル読み込みには数分かかるため長めが既定です。待機中も停止ボタンは効きます')}
    {_num_row('通信断リトライ：待ち秒（2回目以降）', 'llm_retry_wait_2', llm.retry_wait(2), '2回目以降の再試行までの待ち時間（秒）')}
    {_num_row('Max Tokens：本文生成（1次出力）', 'max_tokens_chapter', pipeline.body_max_tokens(), '本文生成は別スレッド実行のため、実行時は Context Window の80%を自動使用します（表示値は実行値です）。思考トークンも内数です')}
    {_num_row('Max Tokens：要約', 'max_tokens_summary', pipeline.max_tokens('max_tokens_summary', 'MAX_TOKENS_SUMMARY', 4096), '章の終了後に、次章へ渡す要約と状態スナップショットを作る枠です。状態は詳細に記録するため、思考分も含めて余裕を持たせています')}
    {_num_row('Max Tokens：2次修正', 'max_tokens_revise', pipeline.revise_max_tokens(True), '2次修正も別スレッド実行のため、実行時はモデル切替時はこの値（2次用 Context Window の80%）、同モデル時は通常ウィンドウの80%（' + format(pipeline.revise_max_tokens(False), ',') + '）を自動使用します（表示値は実行値です）')}
    {_num_row('Temperature', 'temperature', pipeline.temperature())}
    {_num_row('思考予算 reasoning_budget_tokens（0＝サーバー任せ）', 'reasoning_budget_tokens', llm.reasoning_budget(), 'thinking の上限の目安です。ジョブ表示のメーター（budget）にも使います')}
    <div class='row'>工程ごとの思考の強さ reasoning_effort（#97 H。指定なし＝送らない＝従来どおり。ローカルの接続先にだけ送ります。状態更新と2次修正で弱めると品質が落ちた実測があるため、変えるときは成果物を比べてください）</div>
    <div class='row'>章概要<select name='reasoning_effort_outline'>{_effort_opts('reasoning_effort_outline')}</select></div>
    <div class='row'>展開計画<select name='reasoning_effort_plan'>{_effort_opts('reasoning_effort_plan')}</select></div>
    <div class='row'>生成指示書<select name='reasoning_effort_design'>{_effort_opts('reasoning_effort_design')}</select></div>
    <div class='row'>本文<select name='reasoning_effort_body'>{_effort_opts('reasoning_effort_body')}</select></div>
    <div class='row'>状態更新<select name='reasoning_effort_state'>{_effort_opts('reasoning_effort_state')}</select></div>
    <div class='row'>要約<select name='reasoning_effort_summary'>{_effort_opts('reasoning_effort_summary')}</select></div>
    <div class='row'>2次修正<select name='reasoning_effort_revise'>{_effort_opts('reasoning_effort_revise')}</select></div>
    <div class='row'>文書解析・初期状態<select name='reasoning_effort_analysis'>{_effort_opts('reasoning_effort_analysis')}</select></div>
    <div class='row'><label><input type='checkbox' name='web_search_enabled' value='1' {'checked' if db.get_setting('web_search_enabled', '1') != '0' else ''}> Web検索を有効にする（用語・キャラクター検索。外部へ送るのは検索語のみ）</label></div>
    {_search_sources_html()}
    <div class='row'><label><input type='checkbox' name='show_fanfic_button' value='1' {'checked' if db.get_setting('show_fanfic_button', '1') != '0' else ''}> 二次創作ボタンを表示する</label></div>
    <button>保存</button>
    <div id='tokenOver' style='color:#e5484d;font-weight:bold;margin-top:.5em'></div>
    <p>保存すると即時反映されます（コンテナ再起動は不要）。モデル自体は相手先API準拠で、
    各リクエスト時点でサーバーがサーブ中のモデルが使われます。</p></div></form>
    <script>
    (function () {{
      var ctxSel = document.querySelector('select[name="ctx_window"]');
      var revSel = document.querySelector('select[name="ctx_window_revise"]');
      var names = ['max_tokens_outline', 'max_tokens_design', 'max_tokens_chapter',
                   'max_tokens_summary', 'max_tokens_revise'];
      function alloc(ctx) {{
        function v(pct, lo) {{ var n = Math.floor(ctx * pct / 256) * 256; return Math.max(lo, n); }}
        return {{
          max_tokens_outline: v(0.90, 4096), max_tokens_design: v(0.45, 4096),
          max_tokens_chapter: v(0.80, 4096), max_tokens_summary: v(0.10, 4096)
        }};
      }}
      function field(n) {{ return document.querySelector('input[name="' + n + '"]'); }}
      function check() {{
        var ctx = ctxSel ? (parseInt(ctxSel.value || '0', 10) || 0) : 0;
        var rc = revSel ? (parseInt(revSel.value || '0', 10) || 0) : 0;
        var over = [];
        names.forEach(function (n) {{
          var el = field(n);
          var v = parseInt((el && el.value) || '0', 10) || 0;
          var win = (n === 'max_tokens_revise') ? rc : ctx;
          if (win && v > Math.floor(win * 0.9)) over.push(n.replace('max_tokens_', ''));
        }});
        var msg = '';
        if (over.length) {{
          msg = 'ウィンドウの90%を超えている項目があります（' + over.join('、')
            + '）。各工程は別スレッド実行のため合計は無関係で、実行時は90%で頭打ちになります';
        }}
        ['tokenOver', 'tokenOverTop'].forEach(function (id) {{
          var w = document.getElementById(id);
          if (w) w.textContent = msg;
        }});
      }}
      function applyCtx() {{
        if (!ctxSel) return;
        var c = parseInt(ctxSel.value || '0', 10) || 0;
        var a = alloc(c);
        Object.keys(a).forEach(function (n) {{ var el = field(n); if (el) el.value = a[n]; }});
        var nt = field('design_no_truncate');
        var df = field('max_tokens_design');
        if (nt && nt.checked && df && c) df.value = Math.max(4096, Math.floor(c * 0.9 / 256) * 256);
        check();
      }}
      function revNote() {{
        var el = document.getElementById('reviseAlloc');
        if (!revSel) return;
        var rc = parseInt(revSel.value || '0', 10) || 0;
        var v = Math.max(4096, Math.floor(rc * 0.8 / 256) * 256);
        if (el) el.textContent = rc ? ' → モデル変更時の2次修正 Max Tokens: ' + v.toLocaleString() + '（この値の80%）' : '';
        var f = field('max_tokens_revise');
        if (f && rc) f.value = v;
        check();
      }}
      if (ctxSel) {{
        ctxSel.addEventListener('change', applyCtx);
        ctxSel.addEventListener('input', applyCtx);
      }}
      if (revSel) {{
        revSel.addEventListener('change', revNote);
        revSel.addEventListener('input', revNote);
      }}
      var ntBox = field('design_no_truncate');
      if (ntBox) ntBox.addEventListener('change', applyCtx);
      window.HAlloc = applyCtx;
      window.HCheck = check;
      window.HRev = revNote;
      revNote();
      names.forEach(function (n) {{
        var el = field(n);
        if (el) el.addEventListener('input', check);
      }});
      check();
    }})();
    </script>
    {_usage_card()}
    {_test_card()}
    <div class='card'><h2>データのバックアップ／復元</h2>
    <p>作品・設定・用語DBはすべてボリューム（/data と /works）に保存されるため、コンテナを再構築しても
    ボリュームを引き継げばデータはそのまま残ります。別の環境へ移す場合や、ボリュームごと作り直す場合に備えて、
    データ一式を zip でバックアップ／復元できます。API キーと Webhook URL はバックアップに含めません（復元時は今の値を引き継ぎます）。</p>
    <div class='row'><a href='/backup'><button>バックアップをダウンロード（zip）</button></a></div>
    <form method='post' action='/restore' enctype='multipart/form-data'>
    <div class='row'>バックアップ zip<input type='file' name='file' accept='.zip' required></div>
    <button>バックアップから復元</button></form>
    <p>復元は DB を置き換え、生成ファイルを書き戻します（既存の追加ファイルは残ります）。
    実行中のジョブがないときに行い、復元後はコンテナの再起動を推奨します。</p></div>
    <div class='card' style='text-align:center'>
    <a href='{DOCKERHUB_URL}' target='_blank' rel='noopener' style='text-decoration:none;color:#9fd0ff'>
    {DOCKERHUB_SVG}
    <div style='font-weight:bold;margin-top:.2em'>Docker Hub</div>
    <div>yuichi894/novel-harness</div></a>
    <p>novel-harness v{APP_VERSION} ／ イメージの更新は Docker Hub から取得してください</p></div>"""
    return page("設定", body)


@router.post("/settings")
def settings_save(strata_base_url: str = Form(""), strata_api_key: str = Form(""),
                  revise_model_hint: str = Form(""), chat_webhook_url: str = Form(""),
                  ctx_window: str = Form(""), ctx_window_revise: str = Form(""),
                  max_tokens_outline: str = Form(""),
                  max_tokens_design: str = Form(""), max_tokens_chapter: str = Form(""),
                  max_tokens_summary: str = Form(""), max_tokens_revise: str = Form(""),
                  temperature: str = Form(""), reasoning_budget_tokens: str = Form(""),
                  reasoning_effort_outline: str = Form(None),
                  reasoning_effort_plan: str = Form(None),
                  reasoning_effort_design: str = Form(None),
                  reasoning_effort_body: str = Form(None),
                  reasoning_effort_state: str = Form(None),
                  reasoning_effort_summary: str = Form(None),
                  reasoning_effort_revise: str = Form(None),
                  reasoning_effort_analysis: str = Form(None),
                  web_search_enabled: str = Form(""),
                  show_fanfic_button: str = Form(""),
                  design_no_truncate: str = Form(""),
                  loop_detect: str = Form(""), loop_body_only: str = Form(""),
                  parser_retry: str = Form(""),
                  drop_source_after_analysis: str = Form(""),
                  term_check_max: str = Form(""),
                  llm_retry_max: str = Form(""), llm_retry_wait_1: str = Form(""),
                  llm_retry_wait_2: str = Form(""),
                  llm_provider: str = Form(""),
                  zai_consent: str = Form(""), sakura_consent: str = Form(""),
                  chat_webhook_clear: str = Form(""),
                  search_sources_form: str = Form(""),
                  search_source: List[str] = Form([]),
                  zai_base_url: str = Form(""), zai_api_key: str = Form(""),
                  zai_model: str = Form(""), zai_model_custom: str = Form(""),
                  zai_revise_model: str = Form(""), zai_revise_model_custom: str = Form(""),
                  zai_thinking: str = Form(""),
                  zai_congestion_max: str = Form(""), zai_congestion_wait: str = Form(""),
                  zai_limit_calls: str = Form(""), zai_limit_out_tokens: str = Form(""),
                  sakura_limit_calls: str = Form(""), sakura_limit_out_tokens: str = Form(""),
                  sakura_base_url: str = Form(""), sakura_api_key: str = Form(""),
                  sakura_model: str = Form(""), sakura_model_custom: str = Form(""),
                  sakura_revise_model: str = Form(""), sakura_revise_model_custom: str = Form(""),
                  sakura_plan: str = Form(""), models_refresh: str = Form(""),
                  openai_service: str = Form(""), compat_consent: str = Form(""),
                  compat_base_url: str = Form(""), compat_api_key: str = Form(""),
                  compat_model: str = Form(""), compat_model_custom: str = Form(""),
                  compat_revise_model: str = Form(""), compat_revise_model_custom: str = Form(""),
                  compat_limit_calls: str = Form(""), compat_limit_out_tokens: str = Form("")):
    if llm_provider == "openai":
        # 画面は「ローカル／OpenAI 互換 API＋サービス」。内部の接続先 ID は従来どおり zai／sakura／compat
        llm_provider = openai_service if openai_service in EXTERNAL_IDS else "local"
    errs = _save_providers(llm_provider, {"zai": zai_consent, "sakura": sakura_consent,
                                          "compat": compat_consent}, {
        "zai": (zai_base_url, zai_api_key, zai_model, zai_model_custom,
                zai_revise_model, zai_revise_model_custom),
        "sakura": (sakura_base_url, sakura_api_key, sakura_model, sakura_model_custom,
                   sakura_revise_model, sakura_revise_model_custom),
        "compat": (compat_base_url, compat_api_key, compat_model, compat_model_custom,
                   compat_revise_model, compat_revise_model_custom),
    }, zai_thinking, sakura_plan, {"zai": (zai_limit_calls, zai_limit_out_tokens),
                                   "sakura": (sakura_limit_calls, sakura_limit_out_tokens),
                                   "compat": (compat_limit_calls, compat_limit_out_tokens)})
    if models_refresh in EXTERNAL_IDS:
        providers.refresh_models(models_refresh)  # 「保存してモデル一覧を取得」（保存後の URL・キーで）
    # 混雑時の再試行（#41 ③）。欄の無い旧い送信や数字以外では変えない
    for key, raw, lo, hi in (("congestion_max", zai_congestion_max, 0, 10),
                             ("congestion_wait", zai_congestion_wait, 1, 120)):
        try:
            if raw.strip():
                db.set_setting(providers.pkey("zai", key), str(max(lo, min(hi, int(raw.strip())))))
        except ValueError:
            pass
    # #44：URL を変えたのにキーを入れ直していなければ、保存済みのキーを消す
    # （キーを再表示しない設計を、URL の書き換えで回り込ませない）
    old_local = llm.base_url()
    new_local = (strata_base_url.strip() or llm.ENV_BASE_URL).rstrip("/")
    db.set_setting("strata_base_url", strata_base_url.strip())
    if strata_api_key.strip():
        db.set_setting("strata_api_key", strata_api_key.strip())
    elif new_local != old_local and db.get_setting("strata_api_key", ""):
        db.set_setting("strata_api_key", "")
        errs.append("keycleared_local")
    db.set_setting("revise_model_hint", revise_model_hint.strip())
    # #45：Webhook URL は API キーと同じ扱い（空欄なら変えない・消すのは明示の操作）
    if chat_webhook_url.strip():
        hook = chat_webhook_url.strip()
        # #115：http:// か https:// で始まり、ホスト名がある URL だけ保存する
        if notify.is_valid_webhook_url(hook):
            db.set_setting("chat_webhook_url", hook)
        else:
            errs.append("webhook")
    elif chat_webhook_clear == "1":
        db.set_setting("chat_webhook_url", "")
    db.set_setting("web_search_enabled", "1" if web_search_enabled == "1" else "0")
    # #51：調べる辞典。欄の無い旧い画面からの送信では変えない。全部 OFF は保存しない
    if search_sources_form == "1":
        picked = [sid for sid in search.SOURCE_IDS if sid in (search_source or [])]
        if picked:
            db.set_setting("search_sources", ",".join(picked))
        else:
            errs.append("sources")
    db.set_setting("show_fanfic_button", "1" if show_fanfic_button == "1" else "0")
    db.set_setting("design_no_truncate", "1" if design_no_truncate == "1" else "0")
    db.set_setting("loop_detect", "1" if loop_detect == "1" else "0")
    db.set_setting("loop_body_only", "1" if loop_body_only == "1" else "0")
    # 工程ごとの reasoning_effort（#97 H）。欄の無い送信では変えない。空と不正な値は「指定なし」
    for _k in ("outline", "plan", "design", "body", "state", "summary", "revise", "analysis"):
        _v = locals().get(f"reasoning_effort_{_k}")
        if _v is not None:
            _v = _v.strip().lower()
            db.set_setting(f"reasoning_effort_{_k}", _v if _v in ("low", "medium", "high") else "")
    db.set_setting("parser_retry", "1" if parser_retry == "1" else "0")
    db.set_setting("drop_source_after_analysis", "1" if drop_source_after_analysis == "1" else "0")
    # 再配置より前に Context Window を検証する。不正な値で各 Max Tokens を上書きしない
    ctx_changed_to = int(ctx_window.strip()) if _valid_number("ctx_window", ctx_window.strip()) else None
    numeric = {
        "ctx_window": ctx_window, "ctx_window_revise": ctx_window_revise,
        "max_tokens_outline": max_tokens_outline, "max_tokens_design": max_tokens_design,
        "max_tokens_chapter": max_tokens_chapter, "max_tokens_summary": max_tokens_summary,
        "max_tokens_revise": max_tokens_revise, "temperature": temperature,
        "reasoning_budget_tokens": reasoning_budget_tokens,
        "term_check_max": term_check_max, "llm_retry_max": llm_retry_max,
        "llm_retry_wait_1": llm_retry_wait_1, "llm_retry_wait_2": llm_retry_wait_2,
    }
    # Context Window が変わったら、各 Max Tokens を比率で自動再配置する。
    if ctx_changed_to is not None and ctx_changed_to >= 1 and ctx_changed_to != pipeline.ctx_window():
        alloc = pipeline.allocate_tokens(ctx_changed_to)
        for key in ("max_tokens_outline", "max_tokens_design", "max_tokens_chapter", "max_tokens_summary"):
            numeric[key] = str(alloc[key])
        # max_tokens_revise は2次用ウィンドウの80%が実行値で、表示も実行値から
        # 描画するため、通常ウィンドウの再配置では上書きしない。
    # 範囲外・数値でない値は保存せず、前の値のままにして画面で知らせる。
    for key, val in numeric.items():
        val = val.strip()
        if not val:
            # 通信断リトライは従来どおり、空欄で既定値に戻す。
            # それ以外の欄（思考予算を含む）は空欄なら変更しない。
            if key in ("llm_retry_max", "llm_retry_wait_1", "llm_retry_wait_2"):
                db.set_setting(key, "")
            continue
        if _valid_number(key, val):
            db.set_setting(key, val)
        else:
            errs.append(f"number_{key}")
    err = ",".join(dict.fromkeys(errs))
    return RedirectResponse("/settings" + (f"?err={err}" if err else ""), status_code=303)


# 数値設定の範囲（#114）：キー → (表示名, 種類, 下限, 上限)。上限 None は制限なし。
_POSITIVE = ("int", 1, None)
NUMERIC_SETTINGS = {
    "ctx_window": ("Context Window", *_POSITIVE),
    "ctx_window_revise": ("2次修正用 Context Window", *_POSITIVE),
    "max_tokens_outline": ("Max Tokens：概要生成", *_POSITIVE),
    "max_tokens_design": ("Max Tokens：生成指示書・文書解析", *_POSITIVE),
    "max_tokens_chapter": ("Max Tokens：本文生成（1次出力）", *_POSITIVE),
    "max_tokens_summary": ("Max Tokens：要約", *_POSITIVE),
    "max_tokens_revise": ("Max Tokens：2次修正", *_POSITIVE),
    "temperature": ("Temperature", "float", 0, 2),
    "reasoning_budget_tokens": ("思考予算 reasoning_budget_tokens", "int", 0, None),
    "term_check_max": ("用語チェック：1回に調べる語の上限", "int", 1, 20),
    "llm_retry_max": ("通信断リトライ：最大回数", "int", 0, None),
    "llm_retry_wait_1": ("通信断リトライ：待ち秒（1回目）", "int", 0, None),
    "llm_retry_wait_2": ("通信断リトライ：待ち秒（2回目以降）", "int", 0, None),
}
_INT_RE = re.compile(r"[+-]?[0-9]+")
_FLOAT_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def _valid_number(key: str, val: str) -> bool:
    """半角の数字だけ受け付ける（int()/float() が許す 1_000 や inf・nan は弾く）。"""
    _, kind, lo, hi = NUMERIC_SETTINGS[key]
    if not (_INT_RE if kind == "int" else _FLOAT_RE).fullmatch(val):
        return False
    try:
        n = int(val) if kind == "int" else float(val)
    except (ValueError, OverflowError):
        return False
    return n >= lo and (hi is None or n <= hi)


for _key, (_label, _kind, _lo, _hi) in NUMERIC_SETTINGS.items():
    if _kind == "float":
        _rule = f"{_lo}〜{_hi}の数値"
    elif _hi is not None:
        _rule = f"{_lo}〜{_hi}の整数"
    else:
        _rule = f"{_lo}以上の整数"
    SETTINGS_ERRORS[f"number_{_key}"] = (
        f"「{_label}」は{_rule}で入れてください（半角数字）。この欄は変更していません（ほかの設定は保存しました）。")


def _pick_model(sel, custom):
    """モデル欄の値：リストの選択、または「その他」なら手入力（制御文字は除く）。"""
    if sel == CUSTOM_MODEL:
        return "".join(ch for ch in (custom or "").strip() if ch.isprintable())[:100]
    return (sel or "").strip()[:100]


def _billing_warning(pid):
    """課金モデルを使う設定になったときの警告文（料金と上限）。"""
    spec = providers.PROVIDERS[pid]
    parts = []
    for m in dict.fromkeys([providers.model(pid), providers.revise_model(pid)]):
        if not providers.is_billable(pid, m):
            continue
        info = providers.find_model(pid, m)
        if pid == "sakura":
            price = "従量課金プラン（料金はさくらの料金表を確認してください）"
        elif info and info.get("price"):
            pin, pout = info["price"]
            price = (f"100万トークンあたり 入力 ${pin:.2f}／出力 ${pout:.2f}"
                     f"（料金確認日 {providers.PRICING_CHECKED_ON}）")
        else:
            price = "料金不明（カタログに無いモデルのため、課金の可能性があります）"
        parts.append(f"・{m}：{price}")
    lim = providers.billing_limits(pid)
    lim_txt = (f"上限：呼び出し {lim[0]:,} 回・出力 {lim[1]:,} トークン（どちらかに達したら送信を止めます）"
               if lim else "上限：未設定（設定するまで課金モデルでは送信しません）")
    return (f"{spec['label']} の課金モデルを使う設定です。生成すると料金が発生します。\n"
            + "\n".join(parts) + "\n" + lim_txt)


def _save_providers(choice, consents, fields, zai_thinking, sakura_plan, limits=None):
    """接続先の設定を保存する。戻り値は画面に出すエラー・お知らせの種類のリスト。

    フォームに接続先の欄が無い送信（旧い画面・テスト）では何も変えない。
    同意は接続先ごとに記録し（#48）、選んだ外部の接続先に同意が無ければローカルのままにする。
    URL を変えたのに同じ送信でキーを入れ直していなければ、保存済みのキーを消す（#44）。
    """
    if not choice:
        return []
    errs = []
    prev_use = (providers.active_provider_id(),)  # 保存前の「使う設定」（警告を積み増さないため）
    if providers.is_external(prev_use[0]):
        prev_use += (providers.model(prev_use[0]), providers.revise_model(prev_use[0]))
    # さくらの「（無料）」と課金ガードはプランで決まるので、モデルの判定より先に保存する
    db.set_setting(providers.pkey("sakura", "plan"), "free" if sakura_plan == "free" else "paid")
    for pid, (lc, lt) in (limits or {}).items():
        # 課金の上限（#41 ④）。空欄・数字以外・0以下は変えない
        for key, raw in (("limit_calls", lc), ("limit_out_tokens", lt)):
            try:
                v = int((raw or "").strip())
            except ValueError:
                continue
            if v > 0:
                db.set_setting(providers.pkey(pid, key), str(v))
    for pid, (url, key, model, model_c, rev, rev_c) in fields.items():
        url = url.strip()
        before = providers.base_url(pid)  # 実際に使う URL（空欄なら既定値・末尾 / なし）
        if not url or url.startswith("https://"):
            db.set_setting(providers.pkey(pid, "base_url"), url.rstrip("/"))
        else:
            errs.append("url")
        url_changed = providers.base_url(pid) != before
        if url_changed:
            providers.clear_models(pid)  # 別の接続先の一覧を残さない
        if key.strip():
            db.set_setting(providers.pkey(pid, "api_key"), key.strip())
            providers.clear_models(pid)
            providers.refresh_models(pid)  # キーを入れたら、その場でモデル一覧を取得する
        elif url_changed and providers.api_key(pid):
            db.set_setting(providers.pkey(pid, "api_key"), "")
            errs.append(f"keycleared_{pid}")
        m = _pick_model(model, model_c)
        if m:
            db.set_setting(providers.pkey(pid, "model"), m)
        db.set_setting(providers.pkey(pid, "revise_model"), _pick_model(rev, rev_c))
        db.set_setting(providers.pkey(pid, "consent"), "1" if consents.get(pid) == "1" else "0")
    db.set_setting(providers.pkey("zai", "thinking"), "1" if zai_thinking == "1" else "0")
    if choice not in providers.PROVIDERS or not providers.PROVIDERS[choice].get("selectable"):
        choice = "local"
    if choice == "compat" and not (providers.base_url("compat") and providers.model("compat")):
        choice = "local"
        errs.append("compat_incomplete")
    if providers.is_external(choice) and not providers.has_consent(choice):
        choice = "local"
        errs.append("consent")
    if providers.is_external(choice):
        billable = [m for m in (providers.model(choice), providers.revise_model(choice))
                    if providers.is_billable(choice, m)]
        if billable and not providers.billing_limits(choice):
            # 課金モデルを使う設定で上限が未設定なら、その接続先には切り替えない（統合仕様15）
            popups.push("billing_warn", "課金の上限を設定してください",
                        _billing_warning(choice), group="billing_warn")
            choice = "local"
            errs.append("limits")
        elif billable:
            after = (choice, providers.model(choice), providers.revise_model(choice))
            if after != prev_use:
                popups.push("billing_warn", "課金モデルが選ばれています",
                            _billing_warning(choice), group="billing_warn")
    db.set_setting("llm_provider", choice)
    return errs


def _connection_test(pid):
    """外部の接続テスト。戻り値 (成功か, 表示文)。API キーは表示しない。"""
    spec = providers.PROVIDERS[pid]
    if not providers.api_key(pid):
        return False, "API キーが未設定です（入力して保存してから試してください）。"
    base = providers.base_url(pid)
    headers = llm._external_headers(pid)
    try:
        if pid != "zai":
            if not base:
                return False, "接続先 URL が未設定です（入力して保存してから試してください）。"
            r = httpx.get(providers.join_url(base, spec["models_path"]), headers=headers, timeout=15)
            what = "モデル一覧を取得できました"
        else:
            m = providers.model(pid)
            if not providers.is_free(pid, m):
                m = providers.default_model(pid)  # テストは必ず無料モデルで行う
            r = httpx.post(providers.join_url(base, spec["chat_path"]), headers=headers, timeout=30,
                           json={"model": m, "max_tokens": 16,
                                 "messages": [{"role": "user", "content": "こんにちは"}]})
            what = f"{m} で応答を受け取りました"
    except httpx.HTTPError as e:
        return False, f"接続できませんでした（{type(e).__name__}）。URL とネットワークを確認してください。"
    if r.status_code == 200:
        if pid != "zai":
            # 接続テストで取った一覧をそのまま控える（もう1回送らない）
            try:
                ids = providers.parse_models_response(r.json())
            except ValueError:
                ids = []
            if ids:
                providers.store_models(pid, ids)
                what += f"（{len(ids)} 件を控えました）"
        return True, f"接続OK（HTTP 200）：{what}"
    return False, str(llm._external_error(r.status_code, r.content, where=spec["label"]))


@router.post("/settings/usage/{pid}/reset")
def settings_usage_reset(pid: str):
    """課金の使用量を0に戻す（#41 ④）。"""
    if pid not in EXTERNAL_IDS:
        return PlainTextResponse("不明な接続先です。", status_code=404)
    providers.reset_usage(pid)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/test/{pid}")
def settings_test(pid: str):
    if pid not in EXTERNAL_IDS:
        return PlainTextResponse("不明な接続先です。", status_code=404)
    ok, msg = _connection_test(pid)
    if ok and pid == "zai":
        msg += "／" + providers.refresh_models(pid)[1]
    color = "#35a45b" if ok else "#e86a6a"
    body = (f"<div class='card'><h2>{esc(providers.PROVIDERS[pid]['label'])} の接続テスト</h2>"
            f"<p style='color:{color};font-weight:bold'>{esc(msg)}</p>"
            "<p><a href='/settings'>設定に戻る</a></p></div>")
    return page("接続テスト", body)


def _snapshot_db(dest):
    """稼働中の DB の一貫したコピーを dest に作る（#23）。

    sqlite3 のオンラインバックアップ API を使う。コピー中にワーカーや画面操作が
    書き込んでも、ある時点で整合した DB になる（ファイルを直接 zip に入れると、
    途中で自動チェックポイントが走ったときに壊れたコピーになり得た）。
    """
    src = sqlite3.connect(db.DB_PATH, timeout=30)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


# バックアップに含めない秘密の設定（#41 仕様31：API キー、#45：Webhook URL）
_SECRET_WHERE = "(key LIKE '%api_key' OR key = 'chat_webhook_url')"


def _strip_api_keys(path):
    """バックアップ用スナップショットから API キーと Webhook URL を消す（#41 仕様31・#45）。

    本番の DB には触らない。DELETE だけでは空きページに値が残るため、
    VACUUM で作り直して生バイト列からも消す（ジャーナルも残さない）。
    """
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute(f"DELETE FROM settings WHERE {_SECRET_WHERE}")
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()


def _current_api_keys():
    """置き換え前の DB にある API キーと Webhook URL（復元後に引き継ぐため・#41 仕様32・#45）。"""
    try:
        conn = sqlite3.connect(db.DB_PATH, timeout=30)
        try:
            return conn.execute(f"SELECT key, value FROM settings "
                                f"WHERE {_SECRET_WHERE} AND value != ''").fetchall()
        finally:
            conn.close()
    except Exception:
        return []


@router.get("/backup")
def backup_download():
    """データ一式（DB＋生成ファイル）を zip でダウンロードする。

    コンテナ再構築時のデータ引き継ぎ用。DB はオンラインバックアップで
    一貫したコピーを取り、それを取り込む（#23）。
    """
    fd, tmp = tempfile.mkstemp(suffix=".zip", dir="/tmp")
    os.close(fd)
    snap = None
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            if os.path.exists(db.DB_PATH):
                sfd, snap = tempfile.mkstemp(suffix=".db", dir="/tmp")
                os.close(sfd)
                _snapshot_db(snap)
                _strip_api_keys(snap)
                z.write(snap, "harness.db")
            base = pipeline.WORKS_DIR
            for root, _dirs, files in os.walk(base):
                for fn in files:
                    p = os.path.join(root, fn)
                    z.write(p, os.path.join("works", os.path.relpath(p, base)))
    except BaseException:
        os.remove(tmp)
        raise
    finally:
        if snap and os.path.exists(snap):
            os.remove(snap)
    # 送信後に一時 zip を消す（放置するとバックアップの度に /tmp へ溜まる）
    return FileResponse(tmp, filename="novel-harness-backup.zip",
                        media_type="application/zip",
                        background=BackgroundTask(os.remove, tmp))


def _valid_sqlite(path) -> bool:
    """復元前の DB 検証：SQLite ヘッダと PRAGMA integrity_check を確認する。"""
    try:
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                return False
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row) and row[0] == "ok"
        finally:
            conn.close()
    except Exception:
        return False


def _sqlite_user_version(path):
    """復元前の DB のスキーマ版（PRAGMA user_version）。読めなければ None（#12）。"""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return None


def _evacuate_current_db():
    """復元で置き換える直前の DB を harness.db.before-restore-<日時> に残す。"""
    if not os.path.exists(db.DB_PATH):
        return
    try:
        conn = sqlite3.connect(db.DB_PATH, timeout=30)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
    except Exception:
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copyfile(db.DB_PATH, f"{db.DB_PATH}.before-restore-{stamp}")


def _restore_name_problem(name):
    """復元 zip のエントリ名の検査（#40）。問題があれば理由、無ければ None。

    許すのは harness.db と works/<相対パス> だけ。絶対パス・`..`・`.`・空の区切り・
    バックスラッシュ・NUL を含むものは、作品フォルダの外へ書く恐れがあるため拒否する。
    """
    if name == "harness.db":
        return None
    if "\\" in name or "\x00" in name:
        return "使えない文字（\\ や NUL）を含む"
    if not name.startswith("works/"):
        return "harness.db と works/ 以外のファイル"
    parts = name[len("works/"):].split("/")
    if any(p in ("", ".", "..") for p in parts):
        return "作品フォルダの外を指す、または形の崩れたパス"
    return None


def _pre_restore_state():
    """復元前の接続先の状態（#54）：実際に使う URL・接続先の選択・同意。"""
    return {
        "local_url": llm.base_url(),
        "urls": {pid: providers.base_url(pid) for pid in EXTERNAL_IDS},
        "provider": db.get_setting("llm_provider", "local") or "local",
        "consents": {pid: db.get_setting(providers.pkey(pid, "consent"), "") for pid in EXTERNAL_IDS},
    }


def _carry_allowed(key, pre):
    """引き継ぐ値が、復元後も同じ接続先に送られるか（#54）。

    API キーは、復元後の「実際に使う URL」が復元前と同じときだけ引き継ぐ。
    細工したバックアップの base_url と今のキーを組み合わせさせないため。
    Webhook URL は URL そのものが秘密なので、従来どおり引き継ぐ。
    """
    if key == "strata_api_key":
        return llm.base_url() == pre["local_url"]
    for pid in EXTERNAL_IDS:
        if key == providers.pkey(pid, "api_key"):
            return providers.base_url(pid) == pre["urls"][pid]
    return True


def _restore_provider_choice(pre):
    """接続先の選択と同意を復元前の値に戻す（#54）。変わった場合は True。

    同意は今の利用者が与えるもので、バックアップから持ち込むものではない。
    """
    changed = (db.get_setting("llm_provider", "local") or "local") != pre["provider"]
    db.set_setting("llm_provider", pre["provider"])
    for pid, v in pre["consents"].items():
        if db.get_setting(providers.pkey(pid, "consent"), "") != v:
            changed = True
        db.set_setting(providers.pkey(pid, "consent"), v)
    return changed


def _key_label(key):
    if key == "strata_api_key":
        return "ローカルの推論サーバー"
    for pid in EXTERNAL_IDS:
        if key == providers.pkey(pid, "api_key"):
            return providers.PROVIDERS[pid]["label"]
    return key


@router.post("/restore")
async def restore_upload(file: UploadFile = File(...)):
    """バックアップ zip からデータを復元する（DB 置き換え＋ファイル書き戻し）。

    堅牢化（Issue #5）：アップロードは一時ファイルへストリーム保存しメモリに
    全量を載せない。DB は置き換え前に検証し、直前の DB を退避する。復元中は
    ワーカーを一時停止し、チェック後に新規ジョブが割り込む競合を防ぐ。
    DB の検証をファイル書き戻しより先に行い、壊れた DB では何も書き換えない。
    """
    pipeline.WORKER_PAUSED.set()
    try:
        if db.one("SELECT id FROM jobs WHERE status IN ('queued','running') LIMIT 1"):
            return PlainTextResponse(
                "実行中・待機中のジョブがあるため復元できません。ジョブの完了後に実行してください。",
                status_code=400)
        fd, upath = tempfile.mkstemp(suffix=".zip", dir="/tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            if not zipfile.is_zipfile(upath):
                return PlainTextResponse("zip ファイルではありません。", status_code=400)
            restored_db = False
            carry_keys = []
            pre_state = None
            blocked_files = []    # 作品フォルダの外へ書く恐れがあり止めたファイル（#40）
            restored_files = 0
            failed_files = []  # 書き戻せなかった works/ 配下のファイル（#37）
            with zipfile.ZipFile(upath) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
                if sum(i.file_size for i in infos) > RESTORE_MAX_TOTAL:
                    return PlainTextResponse(
                        "展開後のサイズが上限（8GB）を超えるため復元を中止しました。",
                        status_code=400)
                # 0巡目：全エントリの名前を、DB を置き換える前に検査する（#40）。
                # 1件でも範囲外・不正なら何も書き換えずに中止する
                for info in infos:
                    why = _restore_name_problem(info.filename)
                    if why:
                        return PlainTextResponse(
                            f"バックアップに不正なパスがあるため復元を中止しました（{why}：{info.filename[:200]}）。"
                            "現在の DB とファイルは書き換えていません。",
                            status_code=400)
                # 1巡目：DB を検証してから置き換える（NG なら何も書き換えない）
                for info in infos:
                    if info.filename != "harness.db":
                        continue
                    tmp = db.DB_PATH + ".restore"
                    with z.open(info) as src, open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if not _valid_sqlite(tmp):
                        os.remove(tmp)
                        return PlainTextResponse(
                            "バックアップ内の harness.db が壊れているため復元を中止しました"
                            "（現在の DB は置き換えていません）。",
                            status_code=400)
                    bver = _sqlite_user_version(tmp)
                    if bver is not None and bver > db.SCHEMA_VERSION:
                        os.remove(tmp)
                        return PlainTextResponse(
                            f"このバックアップは新しい版の DB（版 {bver}）のため"
                            f"復元できません（アプリの対応版は {db.SCHEMA_VERSION}）。"
                            "先にアプリを更新してください。",
                            status_code=400)
                    carry_keys = _current_api_keys()
                    pre_state = _pre_restore_state()
                    _evacuate_current_db()
                    os.replace(tmp, db.DB_PATH)
                    for suf in ("-wal", "-shm"):
                        p = db.DB_PATH + suf
                        if os.path.exists(p):
                            os.remove(p)
                    restored_db = True
                # 2巡目：生成ファイルを書き戻す。DB は既に置き換わっているため、
                # 1件の失敗で全体を 500 にせず、ファイルごとに例外を受け止めて続行し、
                # 失敗した件数とパスを結果画面に出す（#37）。ファイルとフォルダの
                # 名前がぶつかる zip（works/a と works/a/b の両方を含む等）や、
                # 中身の壊れたエントリが対象。壊れ方によって OSError・BadZipFile
                # （CRC 不一致）・zlib.error（deflate の破損）などと例外が変わるため、
                # ファイル単位で Exception を受け止める（失敗は failed_files に
                # 記録して画面に出すので、握り潰しにはならない）
                for info in infos:
                    name = info.filename
                    if not name.startswith("works/"):
                        continue
                    rel = name[len("works/"):]
                    base = os.path.abspath(pipeline.WORKS_DIR)
                    target = os.path.abspath(os.path.join(base, rel))
                    # 既存のシンボリックリンクをたどって外へ書かない（#40）：途中のフォルダを
                    # 作る前と後に、実体のパス（realpath）で作品フォルダの内側か確かめる
                    if not target.startswith(base + os.sep) or not pipeline.within_works(target):
                        blocked_files.append(name)
                        continue
                    opened = False
                    try:
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        if not pipeline.within_works(target):
                            blocked_files.append(name)
                            continue
                        # 最後の要素がリンクなら開かない（O_NOFOLLOW）
                        fdw = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
                        with z.open(info) as src, os.fdopen(fdw, "wb") as dst:
                            opened = True
                            shutil.copyfileobj(src, dst)
                    except Exception:
                        failed_files.append(name)
                        # 書きかけの断片を残さない（完全なファイルと見分けがつかないため）。
                        # 書き込み用に開けた後に失敗した場合だけ消す。開く前の失敗
                        # （権限・名前の衝突など）では既存のファイルが無傷なので触らない
                        if opened and pipeline.within_works(target) \
                                and os.path.isfile(target) and not os.path.islink(target):
                            try:
                                os.remove(target)
                            except OSError:
                                pass
                        continue
                    restored_files += 1
        finally:
            if os.path.exists(upath):
                os.remove(upath)
        # 後処理はワーカーの一時停止を解く前に行う（#37）。解いた後だと、
        # 移行前の復元直後の DB に対してワーカーが先に動く窓ができるため
        bad_art = bad_slug = 0
        skipped_keys = []
        provider_reset = False
        if restored_db:
            db.init_db()
            # API キーはバックアップに含めないため、今のキーを引き継ぐ（#41 仕様32）。
            # 復元した DB にキーがあれば（旧い版のバックアップ等）そちらを優先する
            # ただし API キーは、復元後も同じ接続先 URL のときだけ（#54）
            for k, v in carry_keys:
                if not db.get_setting(k, ""):
                    if pre_state is None or _carry_allowed(k, pre_state):
                        db.set_setting(k, v)
                    else:
                        skipped_keys.append(_key_label(k))
            if pre_state is not None:
                provider_reset = _restore_provider_choice(pre_state)
            pipeline.migrate_artifact_rows()  # 復元した DB の旧行も整理（#7・冪等）
            pipeline.migrate_reserved_sources()  # 復元した素材も改名（#78・冪等）
            # 復元した DB のパスを数えて知らせる（#26）。自動では消さない。
            # 範囲外の成果物は読み取り・削除の関所（read_text / remove_work_file）で無視される
            bad_art, bad_slug = pipeline.audit_paths()
    finally:
        pipeline.WORKER_PAUSED.clear()
    warn = ""
    if restored_db:
        if bad_art or bad_slug:
            warn = ("<p style='color:#b03a3a;font-weight:bold'>注意：作品フォルダの外を指す成果物が "
                    f"{bad_art} 件、不正な作品フォルダ名が {bad_slug} 件ありました。"
                    "これらは読み取り・削除の対象外として扱います。"
                    "心当たりのないバックアップなら、復元前の DB（harness.db.before-restore-*）に戻してください。</p>")
    if skipped_keys:
        warn += ("<p style='color:#b03a3a;font-weight:bold'>注意：接続先 URL が復元前と異なるため、"
                 f"API キーを引き継ぎませんでした（{esc('、'.join(skipped_keys))}）。"
                 "接続先を確かめてから、設定画面でキーを入れ直してください。</p>")
    if provider_reset:
        warn += ("<p style='color:#b03a3a;font-weight:bold'>注意：接続先の選択と外部送信の同意は、"
                 "バックアップの値ではなく復元前の設定のままにしました。"
                 "外部の接続先を使う場合は、設定画面で選び直して同意してください。</p>")
    if blocked_files:
        sample_b = "、".join(esc(n) for n in blocked_files[:5])
        warn += ("<p style='color:#b03a3a;font-weight:bold'>注意：作品フォルダの外へ書く恐れがあるため、"
                 f"書き戻さなかったファイルが {len(blocked_files)} 件あります（例：{sample_b}）。"
                 "作品フォルダ内のシンボリックリンクを確認してください。</p>")
    if failed_files:
        # zip 内のファイル名は外部由来なので必ずエスケープする
        sample = "、".join(esc(n) for n in failed_files[:5])
        more = f" ほか {len(failed_files) - 5} 件" if len(failed_files) > 5 else ""
        warn += ("<p style='color:#b03a3a;font-weight:bold'>注意：書き戻せなかったファイルが "
                 f"{len(failed_files)} 件あります（例：{sample}{more}）。"
                 "ファイルとフォルダの名前がぶつかっているか、バックアップが壊れている可能性があります。"
                 "DB は置き換え済みです。必要なら、復元前の DB（harness.db.before-restore-*）に戻してください。</p>")
    body = f"""
    <div class='card'><h2>復元しました</h2>
    <p>DB：{'置き換えました' if restored_db else 'バックアップに含まれていませんでした'} ／
    生成ファイル：{restored_files} 件を書き戻しました。</p>{warn}
    <p>確実のため、コンテナの再起動を推奨します。</p>
    <p><a href='/settings'>設定に戻る</a> ／ <a href='/'>トップへ</a></p></div>"""
    return page("復元完了", body)
