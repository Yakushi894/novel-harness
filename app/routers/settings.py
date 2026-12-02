"""設定・バックアップ／復元のルータ（#16 段階4で main.py から分離）。"""
import os
import shutil
from datetime import datetime
import sqlite3
import tempfile
import zipfile
from fastapi import APIRouter, Form, File, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, PlainTextResponse
from starlette.background import BackgroundTask
import db
import llm
import pipeline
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


@router.get("/settings")
def settings_form():
    cur_url = db.get_setting("strata_base_url", "") or llm.ENV_BASE_URL
    has_key = bool(db.get_setting("strata_api_key", "") or llm.ENV_API_KEY)
    loaded = llm.loaded_model()
    if llm.MOCK:
        conn = "モックモード"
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
    body = f"""
    <script>window.HAlloc=window.HAlloc||function(){{}};window.HCheck=window.HCheck||function(){{}};window.HRev=window.HRev||function(){{}};</script>
    <form method='post' action='/settings' data-toast='設定を保存しました'>
    <div class='card'><h2>接続先（推論サーバー）</h2>
    <p>状態：{conn}</p>
    <div class='row'>接続先URL（XeStrata の OpenAI 互換API）<input type='text' name='strata_base_url' value="{esc(cur_url)}" placeholder='http://192.168.1.10:8080'></div>
    <div class='row'>APIキー（{'設定済み' if has_key else '未設定'}／空欄なら変更しません。LAN 内でキー不要な場合は空のままでOK）<input type='password' name='strata_api_key' value=''></div>
    <div class='row'>2次修正モデルの目印（ロード中モデルIDに含まれる文字列。空欄なら「1次出力と違うモデルへの変更」で判定）<input type='text' name='revise_model_hint' value="{esc(db.get_setting('revise_model_hint', ''))}" placeholder='例：q4'></div>
    <div class='row'>Synology Chat Webhook URL（空欄なら通知はコンテナのログのみ）<input type='text' name='chat_webhook_url' value="{esc(db.get_setting('chat_webhook_url', ''))}"></div>
    </div>
    <div class='card'><h2>モデル / 生成パラメータ</h2>
    <p style='color:#e5484d;font-weight:bold;margin:.3em 0'>※ 値を変更しても、保存を押すまで変更されません（画面の数値はプレビューです）。</p>
    <div id='tokenOverTop' style='color:#e5484d;font-weight:bold'></div>
    <div class='row'>Context Window（トークン）<select name='ctx_window' onchange='HAlloc()' oninput='HAlloc()'>{ctx_opts}</select> プロンプトに載せる文脈量の目安に使います（実際の上限はサーバー側の最大コンテキストです）。<b>変更すると、その場で下の各 Max Tokens が比率に応じて再配置されます</b>（各工程は別スレッド実行のため、合計ではなく工程ごとに再配置します。手動調整した値も再配置で上書きされます）</div>
    <div class='row'>Context Window（2次修正用）<select name='ctx_window_revise' onchange='HRev()' oninput='HRev()'>{ctx_rev_opts}</select><span id='reviseAlloc' style='font-weight:bold'></span> 2次修正はモデルが変わる前提なので、大きめのモデルに合わせて最大にしておくのが既定です。モデル変更時の2次修正では、この値の<b>80%</b>を Max Tokens に自動設定します。モデルが変わらない場合（スレッドモード等）は、通常の Context Window の80%を使います</div>
    {_num_row('Max Tokens：概要生成', 'max_tokens_outline', pipeline.max_tokens('max_tokens_outline', 'MAX_TOKENS_OUTLINE', 16384), '章概要作成（全体概要・章ごとの概要・修正概要・展開計画）の枠です。別スレッド実行でウィンドウの90%まで使います')}
    {_num_row('Max Tokens：生成指示書・文書解析', 'max_tokens_design', pipeline.design_max_tokens(), '初期読み込み（文書解析）と生成指示書の枠です。文書解析は出力が長くなりがちです（実測で約17,000トークン）。表示値は実行値です')}
    <div class='row'><label class='switch'><input type='checkbox' name='design_no_truncate' value='1' {'checked' if db.get_setting('design_no_truncate', '1') != '0' else ''}><span class='sl'></span></label>生成指示書・文書解析の打ち切り防止（ONなら Context Window の90%まで使い、実際の上限はサーバー側がプロンプト分を差し引いて自動調整します。OFFなら上の入力値が上限）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='loop_detect' value='1' {'checked' if db.get_setting('loop_detect', '1') != '0' else ''}><span class='sl'></span></label>ループ検出（ONなら、同じ文やフレーズが異常に繰り返される生成を自動で止めます。「○○さまならしょうがない」のような決め台詞の繰り返しで誤って止まる場合はOFFにしてください）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='loop_body_only' value='1' {'checked' if db.get_setting('loop_body_only', '0') == '1' else ''}><span class='sl'></span></label>ループ検出は本文のみに適用（ONなら、状態シート・概要・計画などの構造化出力では検出しません。対象は本文生成・続き書き・2次修正だけになります）</div>
    <div class='row'><label class='switch'><input type='checkbox' name='parser_retry' value='1' {'checked' if db.get_setting('parser_retry', '1') != '0' else ''}><span class='sl'></span></label>概要・展開計画の形式崩れを自動で再試行（ONなら、章概要や展開計画の形式が崩れて読み取れなかったときに、形式を指定して最大2回まで自動で生成し直します。回復系の呼び出しは不足分の補完と合わせて1ジョブ3回までです）</div>
    {_num_row('通信断リトライ：最大回数', 'llm_retry_max', llm.retry_max(), '推論サーバーとの一時的な通信断（接続失敗・途中切断・502/503/504）でジョブを即失敗にせず、自動で再試行する最大回数です。0で無効。タイムアウトとループ検出は再試行しません')}
    {_num_row('通信断リトライ：待ち秒（1回目）', 'llm_retry_wait_1', llm.retry_wait(1), '1回目の再試行までの待ち時間（秒）。推論サーバーの再起動やモデル読み込みには数分かかるため長めが既定です。待機中も停止ボタンは効きます')}
    {_num_row('通信断リトライ：待ち秒（2回目以降）', 'llm_retry_wait_2', llm.retry_wait(2), '2回目以降の再試行までの待ち時間（秒）')}
    {_num_row('Max Tokens：本文生成（1次出力）', 'max_tokens_chapter', pipeline.body_max_tokens(), '本文生成は別スレッド実行のため、実行時は Context Window の80%を自動使用します（表示値は実行値です）。思考トークンも内数です')}
    {_num_row('Max Tokens：要約', 'max_tokens_summary', pipeline.max_tokens('max_tokens_summary', 'MAX_TOKENS_SUMMARY', 4096), '章の終了後に、次章へ渡す要約と状態スナップショットを作る枠です。状態は詳細に記録するため、思考分も含めて余裕を持たせています')}
    {_num_row('Max Tokens：2次修正', 'max_tokens_revise', pipeline.revise_max_tokens(True), '2次修正も別スレッド実行のため、実行時はモデル切替時はこの値（2次用 Context Window の80%）、同モデル時は通常ウィンドウの80%（' + format(pipeline.revise_max_tokens(False), ',') + '）を自動使用します（表示値は実行値です）')}
    {_num_row('Temperature', 'temperature', pipeline.temperature())}
    {_num_row('思考予算 reasoning_budget_tokens（0＝サーバー任せ）', 'reasoning_budget_tokens', llm.reasoning_budget(), 'thinking の上限の目安です。ジョブ表示のメーター（budget）にも使います')}
    <div class='row'><label><input type='checkbox' name='web_search_enabled' value='1' {'checked' if db.get_setting('web_search_enabled', '1') != '0' else ''}> Web検索を有効にする（用語・キャラクター検索。外部へ送るのは検索語のみ）</label></div>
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
    <div class='card'><h2>データのバックアップ／復元</h2>
    <p>作品・設定・用語DBはすべてボリューム（/data と /works）に保存されるため、コンテナを再構築しても
    ボリュームを引き継げばデータはそのまま残ります。別の環境へ移す場合や、ボリュームごと作り直す場合に備えて、
    データ一式を zip でバックアップ／復元できます。</p>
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
                  web_search_enabled: str = Form(""),
                  show_fanfic_button: str = Form(""),
                  design_no_truncate: str = Form(""),
                  loop_detect: str = Form(""), loop_body_only: str = Form(""),
                  parser_retry: str = Form(""),
                  llm_retry_max: str = Form(""), llm_retry_wait_1: str = Form(""),
                  llm_retry_wait_2: str = Form("")):
    db.set_setting("strata_base_url", strata_base_url.strip())
    if strata_api_key.strip():
        db.set_setting("strata_api_key", strata_api_key.strip())
    db.set_setting("revise_model_hint", revise_model_hint.strip())
    db.set_setting("chat_webhook_url", chat_webhook_url.strip())
    db.set_setting("web_search_enabled", "1" if web_search_enabled == "1" else "0")
    db.set_setting("show_fanfic_button", "1" if show_fanfic_button == "1" else "0")
    db.set_setting("design_no_truncate", "1" if design_no_truncate == "1" else "0")
    db.set_setting("loop_detect", "1" if loop_detect == "1" else "0")
    db.set_setting("loop_body_only", "1" if loop_body_only == "1" else "0")
    db.set_setting("parser_retry", "1" if parser_retry == "1" else "0")
    db.set_setting("llm_retry_max", llm_retry_max.strip())
    db.set_setting("llm_retry_wait_1", llm_retry_wait_1.strip())
    db.set_setting("llm_retry_wait_2", llm_retry_wait_2.strip())
    # Context Window が変わったら、各 Max Tokens を比率で自動再配置する。
    try:
        new_ctx = int(ctx_window) if ctx_window.strip() else None
    except ValueError:
        new_ctx = None
    if new_ctx and new_ctx != pipeline.ctx_window():
        alloc = pipeline.allocate_tokens(new_ctx)
        max_tokens_outline = str(alloc["max_tokens_outline"])
        max_tokens_design = str(alloc["max_tokens_design"])
        max_tokens_chapter = str(alloc["max_tokens_chapter"])
        max_tokens_summary = str(alloc["max_tokens_summary"])
        # max_tokens_revise は2次用ウィンドウの80%が実行値で、表示も実行値から
        # 描画するため、通常ウィンドウの再配置では上書きしない。
    for key, val in (("ctx_window", ctx_window), ("ctx_window_revise", ctx_window_revise),
                     ("max_tokens_outline", max_tokens_outline),
                     ("max_tokens_design", max_tokens_design), ("max_tokens_chapter", max_tokens_chapter),
                     ("max_tokens_summary", max_tokens_summary), ("max_tokens_revise", max_tokens_revise),
                     ("temperature", temperature), ("reasoning_budget_tokens", reasoning_budget_tokens)):
        val = val.strip()
        if val:
            try:
                float(val)
                db.set_setting(key, val)
            except ValueError:
                pass
    return RedirectResponse("/settings", status_code=303)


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
            restored_files = 0
            failed_files = []  # 書き戻せなかった works/ 配下のファイル（#37）
            with zipfile.ZipFile(upath) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
                if sum(i.file_size for i in infos) > RESTORE_MAX_TOTAL:
                    return PlainTextResponse(
                        "展開後のサイズが上限（8GB）を超えるため復元を中止しました。",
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
                    if not target.startswith(base + os.sep):
                        continue
                    opened = False
                    try:
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with z.open(info) as src, open(target, "wb") as dst:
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
        if restored_db:
            db.init_db()
            pipeline.migrate_artifact_rows()  # 復元した DB の旧行も整理（#7・冪等）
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
