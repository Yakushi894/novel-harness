"""作品まわりのルータ（#16 段階5で main.py から分離）。"""
import os
import re
import time
from fastapi import APIRouter, Form, File, UploadFile
from fastapi.responses import RedirectResponse, PlainTextResponse
import db
import llm
import pipeline
from ui.helpers import (FLOW_STEPS, MIN_CHARS_CHOICES, STAGE_LABEL, _current_work_html, _display_stage, _fmt_ts, _jobs_html, _plan_active_sections, _plan_sections_html, _single_gen_html, _work_head_html, min_chars_options)
from ui.scripts import DROP_SCRIPT_INDEX, DROP_SCRIPT_WORK
from ui.layout import (_ch_status_label, _ch_status_style, _short_title, esc, page)
from pipeline import _active_jobs, enqueue

router = APIRouter()


def setup_banner() -> str:
    if llm.MOCK or llm.base_url():
        return ""
    return ("<div class='card warn'><h2>初回セットアップ</h2>"
            "<p>推論サーバー（XeStrata）の接続先が未設定です。"
            "<a href='/settings'>設定画面</a>で接続先URLを入力してください。"
            "コンテナの環境変数を触る必要はありません。</p></div>")


def _web_search_note():
    """新規ワークスペースの作成欄に出す Web検索の状態（#39：外部へ送るものを明示する）。"""
    if db.get_setting("web_search_enabled", "1") == "0":
        return ("<div class='row' style='color:#8b93a1'>Web検索（用語・キャラクターの意味調べ）は "
                "<b>OFF</b> です。設定画面で ON にできます（ON にすると、用語やキャラクター名などの"
                "検索語だけが外部の検索サイト・辞典に送られます。原稿本文は送りません）。</div>")
    return ("<div class='row' style='color:#8b93a1'>Web検索（用語・キャラクターの意味調べ）は "
            "<b>ON</b> です。用語やキャラクター名などの検索語だけが外部の検索サイト・辞典に送られます"
            "（原稿本文は送りません）。設定画面で OFF にできます。</div>")


@router.get("/")
def index():
    works = db.q("SELECT * FROM works ORDER BY id DESC")
    items = "".join(
        f"<div class='card'><a href='/works/{w['id']}'><b>{esc(w['title'])}</b></a>"
        f" ― 状態：{esc(STAGE_LABEL.get(_display_stage(w), _display_stage(w)))}"
        f" <form method='post' action='/works/{w['id']}/delete' style='display:inline' "
        f"onsubmit=\"return confirm('このワークスペースを削除しますか？（作品データが消えます。用語DBは残ります。実行中・待機中のジョブがある場合は削除できません）')\">"
        f"<button style='background:#b03a3a;border-color:#b03a3a'>削除</button></form></div>"
        for w in works) or "<p>まだワークスペースがありません。左のサイドバーか下のフォームから作成してください。</p>"
    form = """<div class='card'><h2>新規ワークスペース（物語ごとに作成）</h2>
    <form method='post' action='/works' enctype='multipart/form-data'>
    <div class='row'>タイトル<input type='text' name='title' required></div>
    <div class='row'>欲しい内容<textarea name='request' rows='5'></textarea></div>
    <div class='row'>設定資料<textarea name='settings' rows='5'></textarea></div>
    <div class='row'>素材テキスト（任意・作成と同時にアップロード）<input type='file' name='source_file' accept='.txt,.md,.text,text/plain'> <span id='srcName'></span> <button type='button' id='srcClear' style='display:none;background:#b03a3a;border-color:#b03a3a'>選択を削除</button>（画面へドラッグ＆ドロップでもセットできます）</div>
    <div class='row'>章数<input type='text' name='num_chapters' value='3' style='width:4em'></div>
    <div class='row'>章の最低文字数<select name='min_chars'>""" + min_chars_options(0) + """</select>
    （届かない場合は自動で続きを書き足します）</div>
    <div class='row'>モード：
    <label><input type='radio' name='mode' value='switch' checked> 切替モード（1次出力→モデル切替→2次修正）</label><br>
    <label><input type='radio' name='mode' value='thread'> スレッドモード（モデル切替なし・章ごとに別スレッドで完結）</label><br>
    <label><input type='radio' name='mode' value='single'> 単章モード（1章完結・指示を出しながら対話的に詰める）</label></div>
    <div class='row'><label><input type='checkbox' name='continuation' value='1'> 続きを書く（長編向け）</label></div>
    <div class='row' style='color:#c0392b;font-weight:700'>※「続きを書く」の場合、読み込んだ文書は「第0章」として読み込まれます。新しい本文の生成は第1章から始まります。</div>
    """ + _web_search_note() + """
    <button>作成</button></form></div>"""
    steps = "<p class='steps'>工程：" + " ⇒ ".join(FLOW_STEPS) + "</p>"
    return page("小説ハーネス", setup_banner() + steps + items + form + DROP_SCRIPT_INDEX)


@router.post("/works")
async def create_work(title: str = Form(...), request: str = Form(""), settings: str = Form(""),
                      num_chapters: int = Form(3), mode: str = Form("switch"),
                      min_chars: int = Form(0), continuation: int = Form(0),
                      source_file: UploadFile = File(None)):
    # 素材は作品を作る前に検証する（読めない素材で作品だけ残さない・#10）
    source_text = source_name = source_enc = None
    if source_file is not None and source_file.filename:
        raw = await source_file.read(pipeline.UPLOAD_MAX_BYTES + 1)
        if len(raw) > pipeline.UPLOAD_MAX_BYTES:
            return PlainTextResponse(
                f"素材ファイルが大きすぎます（上限 {pipeline.UPLOAD_MAX_BYTES // (1024 * 1024)}MB）",
                status_code=400)
        if raw:
            try:
                source_text, source_enc = pipeline.decode_upload(raw)
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
            try:
                source_name = pipeline.safe_source_name(source_file.filename)
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
    if mode != "single" and not pipeline.valid_chapter_number(num_chapters):
        return PlainTextResponse(
            f"章数は 1〜{pipeline.MAX_CHAPTERS} で指定してください", status_code=400)
    base = re.sub(r"[^a-zA-Z0-9]+", "-", title).strip("-").lower() or "work"
    if mode == "single":
        num_chapters = 1
    wid = db.run(
        "INSERT INTO works(title, slug, request, settings, num_chapters, mode, min_chars, continuation, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (title, f"{base}-tmp", request, settings, num_chapters,
         mode if mode in ("switch", "thread", "single") else "switch",
         min_chars if min_chars in MIN_CHARS_CHOICES else 0, 1 if continuation else 0,
         db.now(), db.now()))
    # slug は一意制約があるため、採番済みの id を含めて確定させる
    # （日本語タイトル同士を同秒に作ると base と時刻だけでは衝突する）。
    slug = f"{base}-{int(time.time()) % 1000000}-{wid}"
    db.run("UPDATE works SET slug=? WHERE id=?", (slug, wid))
    pipeline.work_dir(slug)
    if source_text is not None:
        w = db.one("SELECT * FROM works WHERE id=?", (wid,))
        pipeline.save_artifact(w, None, "source", source_name, source_text)
        if source_enc == "cp932":
            pipeline.add_notice(w, "素材を Shift_JIS として読み込みました")
    return RedirectResponse(f"/works/{wid}", status_code=303)


@router.get("/works/{work_id}")
def work_detail(work_id: int):
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work_id,))
    jobs = db.q("SELECT * FROM jobs WHERE work_id=? ORDER BY id DESC LIMIT 10", (work_id,))
    arts = db.q("SELECT * FROM artifacts WHERE work_id=? ORDER BY id DESC LIMIT 50", (work_id,))
    # 工程バッジの判定は、表示用に直近50件へ絞った arts ではなく全件で行う
    # （異常終了ログ等が増えると、古い plan/draft/final が 50 件の外に出てしまう）
    art_kinds = db.q("SELECT DISTINCT chapter_id, kind FROM artifacts WHERE work_id=? "
                     "AND kind IN ('plan','draft','final','check')", (work_id,))
    # 素材は成果物一覧（最新50件）とは別に全件読む。成果物が増えると
    # アップロード済みファイルが一覧から消えていた（#83）
    sources = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id",
                   (work_id,))
    analysis = pipeline.latest_artifact(work_id, None, "analysis")

    fanfic = int(w.get("fanfic") or 0) == 1
    fanfic_html = ""
    if db.get_setting("show_fanfic_button", "1") != "0":
        fanfic_html = (
            "<div class='card'><h2>二次創作モード</h2>"
            f"<p>現在：<b>{'ON（二次創作として扱います）' if fanfic else 'OFF（文面からのみ判断します）'}</b></p>"
            f"<form method='post' action='/works/{w['id']}/fanfic'>"
            f"<input type='hidden' name='fanfic' value='{'0' if fanfic else '1'}'>"
            f"<button>{'二次創作をOFFにする' if fanfic else '二次創作をONにする'}</button></form>"
            "<p>ONにすると、AIに二次創作であることが伝わり、キャラクター概要の検索・確認が使えるようになります。</p></div>")

    er_lv = pipeline.erotic_level(w)
    er_opts = "".join(
        f"<option value='{k}'{' selected' if k == er_lv else ''}>{v}</option>"
        for k, v in pipeline.EROTIC_LEVELS.items())
    erotic_html = (
        "<div class='card'><h2>描写レベル（R-18）</h2>"
        f"<p>現在：<b>{pipeline.EROTIC_LEVELS[er_lv]}</b></p>"
        f"<form method='post' action='/works/{w['id']}/erotic_level'>"
        f"<select name='level'>{er_opts}</select> <button>変更する</button></form>"
        "<p>性的な描写の強さと配分を、生成プロンプトへの誘導文で調整します（標準＝従来どおり、誘導なし）。"
        "強め・最強は成人向け（R-18）作品向けです。章ごとに上書きもできます（章ページで設定）。</p>"
        "<p>外部API（Z.ai等）で使う作品は OFF を推奨します（センシティブ判定で生成が止まることがあります。"
        "強め・最強はローカル専用推奨）。ただし、設定・資料など入力した文章自体にセンシティブな内容が"
        "ある場合は、OFF でも外部では止まることがあります。</p></div>")

    search_html = ""
    if pipeline.web_search_on(w):
        char_form = ""
        if fanfic:
            char_form = (
                f"<form method='post' action='/works/{w['id']}/search'>"
                "<input type='hidden' name='mode' value='character'>"
                "<div class='row'>キャラクター名<input type='text' name='term' required></div>"
                "<div class='row'>原作名（任意）<input type='text' name='origin'></div>"
                "<button>キャラクター概要を検索して作成</button></form>"
                "<p>Web上の公開資料から、一人称・語尾・口癖・言い回し・立ち振る舞いをまとめた概要を作成し、生成に反映します。</p>")
        search_html = (
            "<div class='card'><h2>Web検索（用語・キャラクター）</h2>"
            f"<form method='post' action='/works/{w['id']}/search'>"
            "<input type='hidden' name='mode' value='word'>"
            "<div class='row'>単語・新語・造語<input type='text' name='term' required></div>"
            "<button>意味を検索して用語メモを作成</button></form>"
            "<p>モデルが知らない単語の意味を、設定画面で選んだ辞典（Wiktionary・Wikipedia・ピクシブ百科事典・ニコニコ大百科・Web）から調べ、用語メモとして生成に反映します。"
            "外部へ送るのは検索語だけで、原稿本文は送りません。</p>"
            f"<form method='post' action='/works/{w['id']}/jobs'>"
            "<input type='hidden' name='kind' value='term_check'>"
            "<button>用語チェックを実行（モデルが知らない単語を自動で調べる）</button></form>"
            "<p>設定・依頼・素材に出てきた、意味を調べる必要がある語（スラング・略語・実在の固有名詞・専門用語）をモデルに指摘させ、"
            "用語DBにあれば再検索せず、なければ検索して用語DBに追加します。登場人物名や作品内の造語は調べません。"
            "概要生成と1次出力の前にも、設定・依頼・素材が前回から変わったときだけ自動で実行されます。</p>"
            + char_form + "</div>")

    if db.get_setting("web_search_enabled", "1") == "0":
        ws_html = ("<p>インターネットから単語の意味を取得：<b>OFF</b>"
                   "（全体設定でWeb検索が無効になっています）</p>")
    else:
        ws_on = pipeline.web_search_on(w)
        ws_html = (
            f"<form method='post' action='/works/{w['id']}/websearch'>"
            f"<input type='hidden' name='web_search' value='{'0' if ws_on else '1'}'>"
            f"<p>インターネットから単語の意味を取得：<b>{'ON' if ws_on else 'OFF'}</b> "
            f"<button>{'OFFにする' if ws_on else 'ONにする'}</button> "
            "<span style='color:#8b93a1'>（OFFの間は、用語の自動チェック・検索をこの作品では行いません）</span></p></form>")

    analysis_html = ""
    if analysis:
        analysis_html = (f"<details class='card'><summary>初期文書解析の結果</summary>"
                         f"<pre>{esc(pipeline.read_text(analysis['path']))}</pre>"
                         "<p>この解析結果は、以降の生成（概要・本文・修正）の文脈に自動で含まれます。</p></details>")

    state_now = pipeline.current_state(w)
    state_html = ""
    if state_now:
        state_html = (f"<details class='card'><summary>現在の状態（状態チェーン）</summary>"
                      f"<pre>{esc(state_now)}</pre>"
                      "<p>各章は開始時点の状態を入力として受け取り、終了状態を次章へ渡します。"
                      "章ごとの入出力状態は各章ページで確認できます。</p></details>")

    min_chars = int(w.get("min_chars") or 0)
    plan_pending = db.get_setting(f"plan_pending:{work_id}", "")
    max_ch_number = max((c["number"] for c in chapters), default=0)
    active_jobs_w = db.q("SELECT * FROM jobs WHERE work_id=? AND status IN ('queued','running')",
                         (work_id,))
    ch_html = ""
    for ch in chapters:
        chars = pipeline.chapter_chars(work_id, ch["id"])
        chars_note = (f"<div class='row'>本文：{chars}文字"
                      + (f"（最低{min_chars}文字）" if min_chars > 0 else "") + "</div>") if chars else ""
        plan_secs = pipeline.get_plan(w, ch)
        p_count = db.one("SELECT COUNT(*) AS c FROM artifacts WHERE work_id=? AND chapter_id=? "
                         "AND kind='plan'", (w["id"], ch["id"]))["c"]
        sec_html = _plan_sections_html(plan_secs, _plan_active_sections(active_jobs_w, ch),
                                       pipeline.plan_section_versions(ch["id"]), p_count)
        plan_block = (f"<details><summary>展開計画（詳細概要・開始/終了状態・内容詳細）</summary>"
                      f"{sec_html}</details>")
        if plan_secs:
            cascade_btn = ""
            if plan_pending == str(ch["number"]) and ch["number"] < max_ch_number:
                cascade_btn = (f"<form method='post' action='/works/{w['id']}/plan_cascade' style='margin-top:.5em'>"
                               f"<input type='hidden' name='chapter_id' value='{ch['id']}'>"
                               f"<button style='background:#2e7d32;border-color:#2e7d32'>OK：第{ch['number'] + 1}章以降を再生成（開始状態の引き継ぎを反映）</button></form>")
            plan_block = f"""
        <form method='post' action='/chapters/{ch['id']}/plan_regen'>
        <div class='row'>展開計画への追加指定（内容詳細・終了状態・次章開始状態を作り直します）<textarea name='notes' rows='2'></textarea></div>
        <button>追加指定を考慮して再生成</button></form>{cascade_btn}
        """ + plan_block
        design_art = pipeline.latest_artifact(w["id"], ch["id"], "prompt")
        design_block = ""
        if design_art:
            design_block = (f"<details><summary>生成指示書</summary>"
                            f"<pre>{esc(pipeline.read_text(design_art['path']))}</pre></details>")
        ch_html += f"""<div class='card' id='ch-{ch['number']}'><h3 title='{esc(ch['title'])}'>第{ch['number']}章 {esc(_short_title(ch['title']))}（<span id='ch-status-{ch['number']}' style='{_ch_status_style(ch['status'])}'>{esc(_ch_status_label(ch['status']))}</span>）</h3>
        {chars_note}
        <form method='post' action='/chapters/{ch['id']}' data-toast='概要を保存しました'>
        <div class='row'>タイトル<input type='text' name='title' value="{esc(ch['title'])}"></div>
        <div class='row'>概要<textarea name='outline' rows='4'>{esc(ch['outline'])}</textarea></div>
        <button>概要を保存（承認）</button></form>
        <form method='post' action='/chapters/{ch['id']}/outline_regen' style='margin-top:.5em'>
        <button>この章の概要だけ再生成</button></form>
        <form method='post' action='/chapters/{ch['id']}/expand_plan' style='margin-top:.5em'>
        <button>この章の展開計画のみ生成</button></form>
        <form method='post' action='/chapters/{ch['id']}/expand_plan_design' style='margin-top:.5em'>
        <button>この章の展開計画・生成指示書再生成</button></form>{plan_block}{design_block}
        <div class='row'><a href='/chapters/{ch['id']}'>章ページを開く（本文・Think・状態・修正要綱で再生成）</a></div>
        <form method='post' action='/chapters/{ch['id']}/delete' onsubmit="return confirm('この章を削除しますか？（本文・概要も消えます。実行中・待機中のジョブがある場合は削除できません）')" style='margin-top:.5em'>
        <button style='background:#b03a3a;border-color:#b03a3a'>この章を削除</button></form></div>"""

    # 工程の「✔ 終了済み」バッジ：直近ジョブの完了、または成果物の揃い具合で判定
    # 直近ジョブが失敗した工程は、成果物が揃っていても「✖ エラー終了」を優先表示する
    _seen_kind = set()
    _job_done = set()
    _failed_ids = {}
    _latest_done_id = 0
    for j in db.q("SELECT id, kind, status FROM jobs WHERE work_id=? ORDER BY id DESC", (work_id,)):
        if j["status"] == "done" and not _latest_done_id:
            _latest_done_id = j["id"]
        if j["kind"] in _seen_kind:
            continue
        _seen_kind.add(j["kind"])
        if j["status"] == "done":
            _job_done.add(j["kind"])
        elif j["status"] == "failed":
            _failed_ids[j["kind"]] = j["id"]
    # エラー終了バッジは「その失敗より後に成功したジョブが1つも無い」場合だけ。
    # 別の工程でも成功があれば復旧済みとみなし、バッジは成果物の状態に戻す
    # （1回のエラーで工程がエラーのままに見える、というユーザー指摘への対応）。
    _job_failed = {k for k, fid in _failed_ids.items() if fid > _latest_done_id}
    _all_ch = {c["id"] for c in chapters}
    _plan_ch = {a["chapter_id"] for a in art_kinds if a["kind"] == "plan"}
    _body_ch = {a["chapter_id"] for a in art_kinds if a["kind"] in ("draft", "final")}
    _final_ch = {a["chapter_id"] for a in art_kinds if a["kind"] == "final"}

    def _badge(done):
        return " <span style='color:#1a7f37;font-weight:700'>✔ 終了済み</span>" if done else ""

    def _badge_f(done, kind):
        if kind in _job_failed:
            return " <span style='color:#b03a3a;font-weight:700'>✖ エラー終了</span>"
        return _badge(done)

    badge_outline = _badge_f(bool(chapters) or "outline" in _job_done, "outline")
    outline_has_body = pipeline.work_has_chapter_body(work_id)
    outline_confirm = ""
    outline_hidden = ""
    if outline_has_body:
        # JS の confirm で止める。hidden の confirm_outline=1 は、古い画面からの
        # 送信や JS 無効時にサーバ側で弾く／通すための印。JS 無効ではダイアログは出ない。
        outline_confirm = (
            " onsubmit=\"return confirm('本文のある章があります。"
            "各章概要を再生成すると題名と概要が更新されます。"
            "同じ番号の章の本文と展開計画は、旧概要のまま残ります。"
            "新しい概要に無い章は本文ごと作品から外れます。実行しますか？')\"")
        outline_hidden = "<input type='hidden' name='confirm_outline' value='1'>"
    badge_expand = _badge_f((bool(_all_ch) and _all_ch <= _plan_ch) or "expand_plans" in _job_done, "expand_plans")
    badge_gen = _badge_f((bool(_all_ch) and _all_ch <= _body_ch) or "generate_chapters" in _job_done, "generate_chapters")
    badge_rev = _badge_f((bool(_all_ch) and _all_ch <= _final_ch) or "revise_all" in _job_done, "revise_all")
    badge_thread = _badge_f((bool(_all_ch) and _all_ch <= _final_ch) or "generate_thread" in _job_done, "generate_thread")
    badge_rev_thread = _badge_f("revise_all" in _job_done, "revise_all")
    badge_check = _badge_f("final_check" in _job_done or any(a["kind"] == "check" for a in art_kinds), "final_check")

    switch_buttons = (
        f"<form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='generate_chapters'><button>3. 1次出力（本文生成・現在ロード中のモデル）</button>{badge_gen}</form>"
        f"<form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='revise_all'><button>4. 2次修正（モデル切替を検知して自動実行）</button>{badge_rev}</form>")
    thread_buttons = (
        f"<form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='generate_thread'><button>3. 本文生成（推敲なし・モデル切替なし）</button>{badge_thread}</form>"
        f"<form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='revise_all'><button>4. 仕上げ修正（監修）のみ（生成済みの章を同モデルで修正）</button>{badge_rev_thread}</form>")

    single_html = ""
    if (w.get("mode") or "switch") == "single":
        sch = next((c for c in chapters if c["number"] >= 1), None)  # 第0章は読み込んだ原稿
        src_names = "".join(
            f"<div>📄 {esc(os.path.basename(a['path']))}</div>"
            for a in sources)
        gen_inner = _single_gen_html(w, sch)
        single_html = f"""
    <div class='card'><h2>単章モード</h2>
    <h3>指示</h3>
    <form method='post' action='/works/{w['id']}/single_act' enctype='multipart/form-data'>
    <div class='row'><textarea name='notes' rows='4' placeholder='書きたい内容・直したい点など'></textarea></div>
    <div class='row'>TXT添付（任意・素材として生成に反映されます）<input type='file' name='file' accept='.txt,.md,.text,text/plain'></div>
    {('<p>添付済み：</p>' + src_names) if src_names else ''}
    <button>生成する</button></form>
    <h3>生成欄</h3>
    <div id='dyn-single'>{gen_inner}</div>
    </div>"""

    range_html = ""
    if (w.get("mode") or "switch") != "single":
        _cont = pipeline.is_continuation(w)
        _def = w["num_chapters"] or 3
        _gen_nums = [c["number"] for c in chapters if c["status"] == "generated"]
        _def_from = (max(_gen_nums) + 1) if _gen_nums else 1
        if _def_from > _def:
            _def_from = _def
        _first_label = ("本文解析＋第0章（読み込んだ文書）終了時の状態解析をして、第1章" if _cont else "第1章")
        range_html = f"""
    <div class='card'><h2>長編向け：範囲指定で生成（概要＋本文・推敲なし）</h2>
    <p>概要を1章ずつ作るので、10章を超える長編でも一括生成の失敗が起きにくい作りです。本文は1次出力（推敲なし）までで止まります。推敲（2次修正／仕上げ）は上の工程ボタンを別に押してください。</p>
    <form method='post' action='/works/{w['id']}/range'>
    <div class='row'>前半：{_first_label}〜第<input type='text' name='x' value='{_def}' style='width:4em'>章までの概要・本文を作成
    <button name='range_mode' value='first'>前半を作成</button></div>
    <div class='row'>後半：第<input type='text' name='from_ch' value='{_def_from}' style='width:4em'>章 〜 第<input type='text' name='to_ch' value='{_def}' style='width:4em'>章
    <button name='range_mode' value='cont'>続きを作成（未生成の章だけ）</button>
    <button name='range_mode' value='redo'>作り直し（生成済みも含む）</button>
    <button name='range_mode' value='regen'>指定章を再生成（計画＋本文）</button></div>
    </form>
    <p>後半は、作成したい範囲を「第○章 〜 第○章」で直接指定します。実行には、開始章の前章の終了状態（キャラ表含む状態チェーン）が必要です。ない場合はお知らせに表示して実行しません。作り直しでは、章概要はそのまま（編集・反映済みの概要を使います）で、展開計画と本文を作り直します（旧本文は前版として自動で残ります）。概要が無い章は、先に概要を作成します。続きを作成・前半を作成でも、展開計画が無い章には詳細概要〜終了状態まで自動で作ってから本文に入ります。「指定章を再生成」は2次修正済みの章も対象で、修正概要がある章はそれを参考に（計画は修正概要から作り直し、本文は修正概要優先で再生成）、無い章は計画（詳細概要〜終了状態）と生成指示書を作り直してから本文を再生成します。{'続き作品では、開始を第1章にすると第0章（読み込んだ文書）の続きとして作成します。' if _cont else ''}</p></div>"""

    notices = db.q("SELECT * FROM notices WHERE work_id=? ORDER BY id DESC LIMIT 20", (work_id,))
    notice_html = ""
    if notices:
        # 直近5件だけを出し、残りは折りたたみに収める（現在状況のお知らせが
        # 増えると用語DBのお知らせが埋もれ、逆も起きるため）。
        _shown = "".join(f"<div>{esc(n['body'])}</div>" for n in notices[:5])
        _rest = notices[5:]
        _fold = ""
        if _rest:
            _fold = (f"<details><summary>過去のお知らせ（{len(_rest)}件）を表示</summary>"
                     + "".join(f"<div>{esc(n['body'])}</div>" for n in _rest)
                     + "</details>")
        notice_html = ("<h3 style='margin-top:1.2em'>お知らせ（現在状況・用語DB）</h3>"
                       + _shown + _fold)

    job_html = _jobs_html(w, jobs)

    def _art_line(a):
        return (f"<div><a href='/artifacts/{a['id']}'>"
                + ("log（異常終了ログ）" if a["kind"] == "log" else esc(a["kind"]))
                + f"</a> {esc(a['path'])} <span class='muted'>作成：{_fmt_ts(a['created_at'])}</span></div>")

    # 成果物は章数×種類で際限なく増えるため、お知らせと同じく直近5件だけを
    # 出し、残りは折りたたみに収める。
    art_html = "".join(_art_line(a) for a in arts[:5])
    if len(arts) > 5:
        art_html += (f"<details><summary>過去の成果物（{len(arts) - 5}件）を表示</summary>"
                     + "".join(_art_line(a) for a in arts[5:])
                     + "</details>")
    source_html = "".join(
        f"<div>📄 <a href='/artifacts/{a['id']}'>{esc(os.path.basename(a['path']))}</a>"
        f" <span class='muted'>作成：{_fmt_ts(a['created_at'])}</span></div>"
        for a in sources)
    if source_html:
        source_html = "<p>アップロード済みファイル：</p>" + source_html

    body = f"""
    <div id='dyn-head'>{_work_head_html(w)}</div>
    {fanfic_html}
    {erotic_html}
    <div class='card'><h2>1. 続き読み込み（素材ファイル：Txt等）</h2>
    <form method='post' action='/works/{w['id']}/upload' enctype='multipart/form-data'>
    <input type='file' name='file' accept='.txt,.md,.text,text/plain'> <button>アップロード</button></form>
    {source_html}
    <p>既存本文や設定資料を取り込むと、続き生成の起点になります。</p>
    <form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='analyze'><button>初期文書解析を実行（アップロード済み文書から基礎資料を作成）</button></form>
    </div>
    {analysis_html}
    {state_html}
    {search_html}
    <div class='card'><h2>現在の作業・お知らせ</h2><div id='dyn-current'>{_current_work_html(w)}</div>{notice_html}</div>
    <div class='card'><h2>工程の実行</h2>
    <p>モード：<b>{'単章モード（1章完結・対話的に詰める）' if (w.get('mode') or 'switch') == 'single' else ('スレッドモード（モデル切替なし・章ごとスレッド）' if (w.get('mode') or 'switch') == 'thread' else '切替モード（1次出力→モデル切替→2次修正）')}</b>（作品情報で変更できます）</p>
    {ws_html}
    <form method='post' action='/works/{w['id']}/jobs'{outline_confirm}><input type='hidden' name='kind' value='outline'>{outline_hidden}<button>2. 次章の内容①：各章概要を生成</button>{badge_outline}</form>
    <form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='expand_plans'><button>2. 次章の内容②：各章を展開（展開計画：詳細概要・開始/終了状態・内容詳細を章ごとに連鎖生成）</button>{badge_expand}</form>
    {thread_buttons if (w.get('mode') or 'switch') in ('thread', 'single') else switch_buttons}
    {single_html}
    <form method='get' action='/works/{w['id']}/download'><button>5. まとめテキストをダウンロード（TXT化・final）</button></form>
    <p><a href='/works/{w['id']}/download?draft=1'>下書きも含めてダウンロード（final が無い章は下書きで補います）</a></p>
    <form method='post' action='/works/{w['id']}/export_combined'><button>5. まとめテキストを作品フォルダに書き出す（一覧PHPで開く用）</button></form>
    <form method='post' action='/works/{w['id']}/jobs'><input type='hidden' name='kind' value='final_check'><button>6. 最終チェック（全章横断：文字数・繰り返し・登場・矛盾）</button>{badge_check}</form></div>
    {range_html}
    <h2>章と概要</h2>
    <form method='post' action='/works/{w['id']}/add_chapter' class='act'>
    第<input type='text' name='number' value='{(max((c['number'] for c in chapters), default=0) + 1)}' style='width:4em'>章を追加する
    <button>章を追加</button>
    <span>空の章（章BOX）を追加します。概要は章ページで直接書くか、概要の再生成・範囲指定の生成で作れます。</span></form>
    {ch_html or '<p>まだ概要がありません。</p>'}
    <div class='card'><h2>ジョブ</h2><div id='dyn-jobs'>{job_html}</div></div>
    <div class='card'><h2>成果物</h2>{art_html or '<p>なし</p>'}</div>
    <div class='card'><h2>作品情報</h2>
    <form method='post' action='/works/{w['id']}/meta' data-toast='作品情報を保存しました'>
    <div class='row'>欲しい内容<textarea name='request' rows='4'>{esc(w['request'])}</textarea></div>
    <div class='row'>設定資料<textarea name='settings' rows='4'>{esc(w['settings'])}</textarea></div>
    <div class='row'>章数<input type='text' name='num_chapters' value='{w['num_chapters']}' style='width:4em'></div>
    <div class='row'>章の最低文字数<select name='min_chars'>{min_chars_options(w.get('min_chars'))}</select>（届かない場合は自動で続きを書き足します）</div>
    <div class='row'>モード：
    <label><input type='radio' name='mode' value='switch' {'checked' if (w.get('mode') or 'switch') == 'switch' else ''}> 切替モード</label>
    <label><input type='radio' name='mode' value='thread' {'checked' if (w.get('mode') or 'switch') == 'thread' else ''}> スレッドモード（切替なし）</label>
    <label><input type='radio' name='mode' value='single' {'checked' if (w.get('mode') or 'switch') == 'single' else ''}> 単章モード（1章完結）</label></div>
    <div class='row'><label><input type='checkbox' name='continuation' value='1' {'checked' if pipeline.is_continuation(w) else ''}> 続きを書く（長編向け）</label></div>
    <div class='row' style='color:#c0392b;font-weight:700'>※「続きを書く」の場合、読み込んだ文書は「第0章」として読み込まれます。新しい本文の生成は第1章から始まります。</div>
    <button>保存</button></form></div>
    <div class='card'><h2>ワークスペースの削除</h2>
    <form method='post' action='/works/{w['id']}/delete' onsubmit="return confirm('このワークスペースを削除しますか？（作品データが消えます。用語DBは残ります。実行中・待機中のジョブがある場合は削除できません）')">
    <button style='background:#b03a3a;border-color:#b03a3a'>このワークスペースを削除</button></form>
    <p>作品データは消えますが、<b>用語DBに覚えた単語の意味は残ります</b>（次回から再検索せず使えます）。</p></div>"""
    active = any(j["status"] in ("queued", "running") for j in jobs)
    return page(w["title"], body + DROP_SCRIPT_WORK.replace("__WID__", str(work_id)),
                current_id=work_id, chapters=chapters,
                live_url=f"/works/{work_id}/live.json" if active else None)


@router.post("/works/{work_id}/delete")
def work_delete(work_id: int):
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if w and _active_jobs(work_id):
        # 実行中のワーカーが削除済み作品へ書き続けてゴースト化するのを防ぐ（#11）
        pipeline.add_notice(
            w, "実行中・待機中のジョブがあるため削除できませんでした。"
               "先に「現在の作業」から停止してください")
        return RedirectResponse(f"/works/{work_id}", status_code=303)
    if w:
        import shutil
        # 復元した DB の slug を無条件に信用しない（#26）：作成時の文字種に
        # 合い、作品フォルダの内側を指す場合だけフォルダを消す。DB の行は消す
        d = os.path.join(pipeline.WORKS_DIR, w["slug"] or "")
        if pipeline.valid_slug(w["slug"]) and pipeline.within_works(d) and not os.path.islink(d):
            shutil.rmtree(d, ignore_errors=True)
        for table in ("notices", "jobs", "artifacts", "chapters", "reviews"):
            db.run(f"DELETE FROM {table} WHERE work_id=?", (work_id,))
        db.run("DELETE FROM works WHERE id=?", (work_id,))
        # 用語DB（glossary）は残す：ワークスペースを消しても単語の意味は覚えている
    return RedirectResponse("/", status_code=303)


@router.post("/works/{work_id}/fanfic")
def work_fanfic(work_id: int, fanfic: int = Form(0)):
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        return PlainTextResponse("not found", status_code=404)
    db.run("UPDATE works SET fanfic=?, updated_at=? WHERE id=?",
           (1 if fanfic else 0, db.now(), work_id))
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/websearch")
def work_websearch(work_id: int, web_search: int = Form(0)):
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        return PlainTextResponse("not found", status_code=404)
    db.run("UPDATE works SET web_search=?, updated_at=? WHERE id=?",
           (1 if web_search else 0, db.now(), work_id))
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/erotic_level")
def work_erotic_level(work_id: int, level: int = Form(1)):
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        return PlainTextResponse("not found", status_code=404)
    db.run("UPDATE works SET erotic_level=?, updated_at=? WHERE id=?",
           (max(0, min(4, level)), db.now(), work_id))
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/search")
def work_search(work_id: int, mode: str = Form("word"), term: str = Form(...), origin: str = Form("")):
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        return PlainTextResponse("not found", status_code=404)
    enqueue(work_id, "search_term", {"mode": mode, "term": term, "origin": origin})
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/meta")
def work_meta(work_id: int, request: str = Form(""), settings: str = Form(""),
              num_chapters: int = Form(3), mode: str = Form("switch"), min_chars: int = Form(0),
              continuation: int = Form(0)):
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        return PlainTextResponse("not found", status_code=404)
    if mode != "single" and not pipeline.valid_chapter_number(num_chapters):
        w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
        pipeline.add_notice(w, f"章数は 1〜{pipeline.MAX_CHAPTERS} で指定してください（保存していません）。")
        return RedirectResponse(f"/works/{work_id}", status_code=303)
    db.run("UPDATE works SET request=?, settings=?, num_chapters=?, mode=?, min_chars=?, continuation=?, updated_at=? WHERE id=?",
           (request, settings, 1 if mode == "single" else num_chapters,
            mode if mode in ("switch", "thread", "single") else "switch",
            min_chars if min_chars in MIN_CHARS_CHOICES else 0, 1 if continuation else 0,
            db.now(), work_id))
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/upload")
async def work_upload(work_id: int, file: UploadFile = File(...)):
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    raw = await file.read(pipeline.UPLOAD_MAX_BYTES + 1)
    if len(raw) > pipeline.UPLOAD_MAX_BYTES:
        return PlainTextResponse(
            f"素材ファイルが大きすぎます（上限 {pipeline.UPLOAD_MAX_BYTES // (1024 * 1024)}MB）",
            status_code=400)
    if not raw:
        return PlainTextResponse("空のファイルです", status_code=400)
    try:
        text, enc = pipeline.decode_upload(raw)
    except ValueError as e:
        return PlainTextResponse(str(e), status_code=400)
    try:
        name = pipeline.safe_source_name(file.filename)
    except ValueError as e:
        return PlainTextResponse(str(e), status_code=400)
    pipeline.save_artifact(w, None, "source", name, text)
    if enc == "cp932":
        pipeline.add_notice(w, "素材を Shift_JIS として読み込みました")
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/jobs")
def work_job(work_id: int, kind: str = Form(...), confirm_outline: str = Form("")):
    if kind not in pipeline.HANDLERS:
        return PlainTextResponse("bad kind", status_code=400)
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        # 存在しない作品にジョブを積むと、ワーカーが work=None で落ちて
        # 孤児ジョブが failed で残る
        return PlainTextResponse("not found", status_code=404)
    # 本文がある作品では、確認済みの印が無い送信ではジョブを登録しない。
    # 画面は confirm 後に confirm_outline=1 を送る。古いページからの送信対策でもある。
    if kind == "outline" and pipeline.work_has_chapter_body(work_id) and confirm_outline != "1":
        w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
        if w:
            pipeline.add_notice(
                w, "本文のある章があるため、各章概要の再生成は確認してから実行してください。")
        return RedirectResponse(f"/works/{work_id}", status_code=303)
    stage = {"analyze": "analyzing", "outline": "outlining",
             "generate_chapters": "generating", "generate_thread": "generating",
             "revise_all": "wait_model"}.get(kind)
    if stage:
        pipeline.remember_stage_before_job(work_id)
        pipeline.set_stage(work_id, stage)
    enqueue(work_id, kind)
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/range")
def work_range(work_id: int, range_mode: str = Form(...),
               x: int = Form(0), from_ch: int = Form(0), to_ch: int = Form(0)):
    """長編向け範囲生成の入口。前提（文書・前章終了状態）が無ければ
    お知らせに「ありません」と出して実行しない。"""
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    cont = pipeline.is_continuation(w)

    def back():
        return RedirectResponse(f"/works/{work_id}", status_code=303)

    # 範囲の上限（#25）。0 は「未指定」として従来どおり各分岐で扱う
    for v in (x, from_ch, to_ch):
        if v and not pipeline.valid_chapter_number(v):
            pipeline.add_notice(w, f"章番号は 1〜{pipeline.MAX_CHAPTERS} で指定してください。")
            return back()

    if range_mode == "first":
        lo = 1
        hi = max(lo, int(x or 0))
        if cont and not db.q("SELECT id FROM artifacts WHERE work_id=? AND kind='source'", (work_id,)):
            pipeline.add_notice(w, "解析する文書がありません（ファイルがアップロードされていません）。"
                                   "先に「1. 続き読み込み」で文書をアップロードしてください。")
            return back()
        payload = {"from": lo, "to": hi, "analyze_first": cont}
    elif range_mode in ("cont", "redo", "regen"):
        lo = int(from_ch or 0)
        if lo < 1:
            pipeline.add_notice(w, "開始の章番号（第1章以降）を指定してください。"
                                   "第0章（読み込んだ文書）は生成・作り直しの対象にできません。")
            return back()
        hi = max(lo, int(to_ch or 0))
        if not pipeline._prev_end_state_exists(w, lo):
            pipeline.add_notice(w, pipeline._missing_state_message(w, lo - 1))
            return back()
        payload = {"from": lo, "to": hi, "redo": range_mode == "redo",
                   "regen": range_mode == "regen"}
    else:
        return PlainTextResponse("bad mode", status_code=400)
    pipeline.remember_stage_before_job(work_id)
    pipeline.set_stage(work_id, "outlining")
    enqueue(work_id, "range_generate", payload)
    return back()


@router.post("/works/{work_id}/add_chapter")
def work_add_chapter(work_id: int, number: int = Form(0)):
    """章追加：空の章（章BOX）を1つ追加する。概要は章ページで書くか、
    概要の再生成・範囲生成で作れる。既にある番号は追加できない。"""
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    n = int(number or 0)
    if not pipeline.valid_chapter_number(n):
        pipeline.add_notice(w, f"追加する章番号を 1〜{pipeline.MAX_CHAPTERS} で指定してください。")
        return RedirectResponse(f"/works/{work_id}", status_code=303)
    if db.one("SELECT id FROM chapters WHERE work_id=? AND number=?", (work_id, n)):
        pipeline.add_notice(w, f"第{n}章は既にあります。")
        return RedirectResponse(f"/works/{work_id}", status_code=303)
    db.run("INSERT INTO chapters(work_id, number, title, outline, status) "
           "VALUES(?,?,'','','outlined')", (work_id, n))
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/jobs/{job_id}/cancel")
def job_cancel(job_id: int):
    row = db.one("SELECT work_id, kind FROM jobs WHERE id=?", (job_id,))
    # 実行中・待機中だけを停止にする。古い画面の「取消」で、完了・失敗済みの
    # 履歴が cancelled に書き換わらないようにする（#22）
    # 待機中だけを先に止める。取り消し時点でまだ queued なら、ワーカーは
    # 状態を戻さないので、ここで作品の状態を戻す（#83）
    cancelled_queued = db.run_count(
        "UPDATE jobs SET status='cancelled', updated_at=? "
        "WHERE id=? AND status='queued'", (db.now(), job_id))
    if not cancelled_queued:
        db.run("UPDATE jobs SET status='cancelled', updated_at=? "
               "WHERE id=? AND status='running'", (db.now(), job_id))
    elif row:
        pipeline.restore_stage_if_idle(row["work_id"], row["kind"])
    return RedirectResponse(f"/works/{row['work_id']}" if row else "/", status_code=303)


@router.post("/works/{work_id}/plan_cascade")
def work_plan_cascade(work_id: int, chapter_id: int = Form(...)):
    """計画再生成が OK だった章の次章以降を、引き継ぎ状態で再生成する。"""
    if not db.one("SELECT id FROM works WHERE id=?", (work_id,)):
        return PlainTextResponse("not found", status_code=404)
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?", (chapter_id, work_id))
    if ch:
        enqueue(work_id, "expand_plans",
                {"from_number": ch["number"] + 1, "cascade": True})
    return RedirectResponse(f"/works/{work_id}", status_code=303)


@router.post("/works/{work_id}/single_act")
async def work_single_act(work_id: int, notes: str = Form(""), file: UploadFile = File(None)):
    """単章モード：指示（TXT添付込み）⇒生成欄。状態に応じて次の工程を自動で選ぶ。

    添付 TXT は素材（source）として保存され、以降の生成すべてに反映される。
    章がない場合は概要生成と生成＋仕上げを続けてキューに入れ、1回の送信で
    生成まで進む。初回生成では指示文を作品の「欲しい内容」へ追記して効かせる。
    """
    w = db.one("SELECT * FROM works WHERE id=?", (work_id,))
    if not w:
        return PlainTextResponse("not found", status_code=404)
    if file is not None and file.filename:
        raw = await file.read(pipeline.UPLOAD_MAX_BYTES + 1)
        if len(raw) > pipeline.UPLOAD_MAX_BYTES:
            return PlainTextResponse(
                f"素材ファイルが大きすぎます（上限 {pipeline.UPLOAD_MAX_BYTES // (1024 * 1024)}MB）",
                status_code=400)
        if raw:
            try:
                text, enc = pipeline.decode_upload(raw)
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
            try:
                name = pipeline.safe_source_name(file.filename)
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
            pipeline.save_artifact(w, None, "source", name, text)
            if enc == "cp932":
                pipeline.add_notice(w, "素材を Shift_JIS として読み込みました")
    # 第0章（続き作品で読み込んだ原稿）は生成の対象にしない
    chs = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 ORDER BY number", (work_id,))
    if chs and chs[0]["status"] in ("generating", "revising"):
        return RedirectResponse(f"/works/{work_id}", status_code=303)  # 生成中は何もしない
    if not chs or chs[0]["status"] in ("outlined", "pending"):
        if notes.strip() and notes.strip() not in (w["request"] or ""):
            db.run("UPDATE works SET request=?, updated_at=? WHERE id=?",
                   (((w["request"] or "") + "\n" + notes.strip()).strip(), db.now(), work_id))
        if not chs:
            enqueue(work_id, "outline")
        enqueue(work_id, "generate_thread")
    else:
        enqueue(work_id, "regen_chapter", {"chapter_id": chs[0]["id"], "notes": notes})
    return RedirectResponse(f"/works/{work_id}", status_code=303)
