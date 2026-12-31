"""工程の実行役。ジョブキューを1本ずつ処理する（推論サーバーが単一なので直列でよい）。

ワークスペース＝物語（作品）単位。工程は
続き読み込み → 次章の内容（概要） → 1次出力 → 2次修正 → PHP・TXT化。
モデルは相手先API準拠：各リクエスト時点でサーバーがサーブ中のモデルを使う。
2次修正は「1次出力に使ったモデルからロード中モデルが変わった」ことを検知して始める。
生成パラメータ（Context Window / Max Tokens 等）は設定画面（DB）から読む。
"""
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import traceback

import db
import llm
import popups
import prompts
import providers
import search
from notify import notify

WORKS_DIR = os.environ.get("WORKS_DIR", "/works")
ENV_REVISE_HINT = os.environ.get("MODEL_Q4_HINT", os.environ.get("MODEL_Q4", ""))


# ---------- 設定（AnythingLLM 風：画面から変更でき、即時反映） ----------

def ctx_window():
    return db.get_int_setting("ctx_window", int(os.environ.get("CTX_WINDOW", "262144")))


def ctx_window_revise():
    """2次修正用 Context Window（モデルが変わる前提で、既定は最大の 524288）。"""
    return db.get_int_setting("ctx_window_revise", 524288)


def allocate_tokens(ctx):
    """Context Window から各工程の Max Tokens を自動再配置する配分（初期値）。

    各工程は独立した呼び出し（別スレッド）で実行され、文脈を持ち越さないため、
    合計で配り合う必要はなく、作業のまとまりごとに枠を決める：
    章概要作成（全体概要・章ごとの概要・修正概要・展開計画）90%／
    初期読み込み・生成指示書（文書解析＋指示書。解析は出力が長くなりがちで
    実測約17,000トークン）45%／本文生成80%／要約・状態更新10%（章の終了後に
    次章へ渡す要約と状態スナップショットを作る工程。状態は登場人物・関係・
    伏線を詳細に記録するため、思考分も含めて余裕を持たせる）／
    2次修正80%（この ctx 基準の値。実行時は対象ウィンドウの80%を使う）。
    256 単位に丸め、工程ごとの下限を保証する。
    """
    def _v(pct, lo):
        return max(lo, (int(int(ctx) * pct) // 256) * 256)
    return {
        "max_tokens_outline": _v(0.90, 4096),
        "max_tokens_design": _v(0.45, 4096),
        "max_tokens_chapter": _v(0.80, 4096),
        "max_tokens_summary": _v(0.10, 4096),
        "max_tokens_revise": _v(0.80, 4096),
    }


def ensure_alloc_v3():
    """配分見直しへの一回限りの移行（v1.25で導入、v1.26で要約枠を10%に拡大）。

    v1.25 未導入の環境では全項目を新配分で上書きし、v1.25 導入済みの環境では
    要約・状態更新の枠だけを新しい値に更新する（他の手動調整には干渉しない）。
    """
    if db.get_setting("alloc_v3", ""):
        return
    alloc = allocate_tokens(ctx_window())
    if db.get_setting("alloc_v2", ""):
        db.set_setting("max_tokens_summary", str(alloc["max_tokens_summary"]))
    else:
        for key, val in alloc.items():
            db.set_setting(key, str(val))
    db.set_setting("alloc_v2", "1")
    db.set_setting("alloc_v3", "1")


def body_max_tokens():
    """本文生成（1次出力・再生成）の Max Tokens。

    本文生成は独立した呼び出し（別スレッド）で実行され、前の生成の文脈を
    引き継がないため、1次出力の設定値で頭打ちにせず、Context Window の
    80%を出力上限としてたっぷり使う。
    """
    return max(4096, (int(ctx_window() * 0.8) // 256) * 256)


def revise_max_tokens(model_changed):
    """2次修正の Max Tokens。

    2次修正も独立した呼び出し（別スレッド）で実行されるため、1次出力の
    トークン数から差し引くような配分はせず、常に対象ウィンドウの80%を使う。
    モデルが変わった場合は2次用 Context Window、変わらない場合は通常の
    Context Window が対象になる。
    """
    ctx = ctx_window_revise() if model_changed else ctx_window()
    return max(4096, (int(ctx * 0.8) // 256) * 256)


def max_tokens(key, env_key, default):
    """設定値 → 環境変数 → Context Window からの自動配分（初期値）の順で解決する。"""
    v = db.get_setting(key, "")
    if v:
        try:
            return int(float(v))
        except ValueError:
            pass
    env = os.environ.get(env_key, "")
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    return allocate_tokens(ctx_window()).get(key, default)


def temperature():
    return db.get_float_setting("temperature", float(os.environ.get("TEMPERATURE", "0.8")))


def revise_hint():
    v = db.get_setting("revise_model_hint", "")
    return v if v else ENV_REVISE_HINT


def design_max_tokens():
    """生成指示書・文書解析の実行時 max_tokens。

    打ち切り防止（設定 design_no_truncate、既定ON）が有効なら、別スレッドの
    上限いっぱい（Context Window の90%）を使う。サーバー（Strata）側が
    プロンプト分を差し引いて自動調整するため大きく渡しても安全で、
    解析・指示書が途中で切れなくなる。無効なら保存済みの設定値を使う。
    """
    if db.get_setting("design_no_truncate", "1") != "0":
        return max(4096, (int(ctx_window() * 0.9) // 256) * 256)
    return max_tokens("max_tokens_design", "MAX_TOKENS_DESIGN", 8192)


def effective_ctx_window(configured=None):
    """入力の上限計算に使う Context Window（#73 段階2・#97）。

    ローカルの XeStrata では、設定値とサーバーの /slots が返す n_ctx の小さい方を使う。
    設定より小さい --max-context で起動していると、設定値のままでは入力上限が過大になるため。
    /slots を取れないとき（失敗・モデル未ロード・外部の接続先）は設定値のまま。
    /slots の結果は llm.slots_status がキャッシュする。出力の Max Tokens や
    外部 API の経路・課金ガードには使わない。
    """
    configured = ctx_window() if configured is None else configured
    try:
        st = llm.slots_status()
    except Exception:
        return configured
    try:
        n_ctx = int((st or {}).get("n_ctx") or 0)
    except (TypeError, ValueError):
        return configured
    if n_ctx > 0:
        return min(configured, n_ctx)
    return configured


def ctx_budget_chars(ctx=None):
    """プロンプトに載せる文脈（設定資料＋素材）の上限。1トークン≒1字で概算。"""
    return max(6000, min(240000, effective_ctx_window(ctx) // 2))


def tail_chars():
    return max(800, min(6000, effective_ctx_window() // 24))


# ---------- 成果物まわり ----------

# 作品フォルダ名（slug）の許容文字。作成時は英数字とハイフンだけで作る
# （routers/works.py の create_work）。復元した DB の slug もこの規則で見る（#26）
# fullmatch で使う（`$` は末尾の改行の手前にもマッチするため、`^…$` と
# match の組み合わせだと "abc\n" を通してしまう）
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,199}")


def valid_slug(slug) -> bool:
    """作品フォルダ名として安全か（`..` や `/` を含まない・#26）。"""
    return isinstance(slug, str) and _SLUG_RE.fullmatch(slug) is not None


def within_works(path) -> bool:
    """path が作品フォルダ（WORKS_DIR）の内側か（シンボリックリンクは解決して判定・#26）。

    復元した DB の artifacts.path を無条件に信用しないための関所。
    読み取り（read_text）と削除（remove_work_file・作品削除）の直前で使う。
    realpath で判定するため、作品フォルダを NAS 上で WORKS_DIR の外へ
    シンボリックリンクしている構成では、リンク先のファイルは読めない。
    """
    if not path or not isinstance(path, str):
        return False
    try:
        base = os.path.realpath(WORKS_DIR)
        target = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    return target.startswith(base + os.sep)


def remove_work_file(path) -> bool:
    """作品フォルダ内のファイルだけを削除する（範囲外・リンクは消さない・#26）。"""
    if not within_works(path) or os.path.islink(path):
        return False
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def audit_paths():
    """範囲外を指す artifacts 行と、不正な slug の作品を数える（復元直後の確認用・#26）。

    自動では削除しない。戻り値は (範囲外の成果物行数, 不正な slug の作品数)。
    """
    bad_art = sum(1 for a in db.q("SELECT path FROM artifacts") if not within_works(a["path"]))
    bad_slug = sum(1 for w in db.q("SELECT slug FROM works") if not valid_slug(w["slug"]))
    return bad_art, bad_slug


def work_dir(slug):
    if not valid_slug(slug):
        raise ValueError(f"作品フォルダ名が不正です：{slug!r}")
    d = os.path.join(WORKS_DIR, slug)
    for sub in ("source", "prompts", "drafts", "summaries", "revised", "final", "states", "thinking", "logs", "live", "plans"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    return d


# ---------- 生成中の逐次表示（ライブ部分保存） ----------
# 生成はコンテナ内のワーカーで進むため、ブラウザを閉じても・セッションが切れても
# 推論とループ検出は継続する。途中経過はここに保存され、画面側はそれを読むだけ。

def _partial_files(work, ch):
    d = os.path.join(work_dir(work["slug"]), "live")
    return (os.path.join(d, f"ch{ch['number']:03d}_body.txt"),
            os.path.join(d, f"ch{ch['number']:03d}_think.txt"))


# プロセスの umask（os.umask は値を書き換えるため、読み込み時に一度だけ取得して戻す）
_UMASK = os.umask(0)
os.umask(_UMASK)


def _default_file_mode():
    """従来の open(path, "w") で作られるファイルと同じ mode（通常 0644）。"""
    return 0o666 & ~_UMASK


def write_text_atomic(path, text):
    """ファイルを原子的（同じフォルダの一時ファイルに書いてから置き換え）に書く（#7・#18・#19）。

    一時ファイル名は mkstemp で一意にする（ワーカーと画面操作が同じ
    ファイルを同時に保存しても衝突しない）。置き換え前に fsync し、
    電源断でも「置き換えだけ記録されて中身が無い」長さ0のファイルが
    残らないようにする。置き換え後のフォルダ fsync はベストエフォート
    （失敗しても書き込み自体は成功扱い）。例外時は一時ファイルを消す。

    mkstemp は一時ファイルを常に 0600 で作るため、そのまま置き換えると
    root だけが読めるファイルになり、Web Station の PHP（http ユーザー）
    から本文が読めなくなる（#19）。既存ファイルは元の mode を引き継ぎ、
    新規は従来の open() と同じ mode（0666 & ~umask）にそろえる。
    """
    try:
        mode = os.stat(path).st_mode & 0o777
    except FileNotFoundError:
        mode = _default_file_mode()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text or "")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def fix_private_file_modes():
    """v1.87 で 0600 になった作品フォルダのファイルを従来の mode に戻す（#19・一回限り）。

    v1.87 の write_text_atomic は mkstemp の 0600 をそのまま残していたため、
    その間に保存・上書きされた本文などが root 専用になっている。作品フォルダ
    配下で mode がちょうど 0600 の通常ファイルだけを対象に、従来の mode
    （0666 & ~umask）へ戻す。完了したら設定に記録し、以後は走らせない。
    """
    if db.get_setting("perm_fix_v19", "") == "1":
        return 0
    fixed = 0
    mode = _default_file_mode()
    for root, _dirs, files in os.walk(WORKS_DIR):
        for name in files:
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
                if os.path.isfile(p) and not os.path.islink(p) and (st.st_mode & 0o777) == 0o600:
                    os.chmod(p, mode)
                    fixed += 1
            except OSError:
                pass
    db.set_setting("perm_fix_v19", "1")
    if fixed:
        print(f"[novel-harness] #19: 0600 になっていた {fixed} 件のファイルの権限を戻しました", flush=True)
    return fixed


def save_partial(work, ch, label, body, think):
    bp, tp = _partial_files(work, ch)
    for path, text in ((bp, body), (tp, think)):
        write_text_atomic(path, text)
    db.set_live("live:work_id", str(work["id"]))
    db.set_live("live:chapter", str(ch["number"]))
    db.set_live("live:label", label)
    db.set_live("live:body_chars", str(len(body or "")))
    db.set_live("live:think_chars", str(len(think or "")))
    db.set_live("live:at", str(time.time()))


def read_partial(work, ch):
    bp, tp = _partial_files(work, ch)
    if not os.path.isfile(bp):
        return None, None
    return read_text(bp), (read_text(tp) if os.path.isfile(tp) else "")


def clear_partial(work, ch):
    for path in _partial_files(work, ch):
        try:
            os.remove(path)
        except OSError:
            pass
    if db.get_live("live:work_id", "") == str(work["id"]) \
            and db.get_live("live:chapter", "") == str(ch["number"]):
        for k in ("live:work_id", "live:chapter", "live:label",
                  "live:body_chars", "live:think_chars", "live:at"):
            db.set_live(k, "")


def progress_writer(work, ch, label, base_body=""):
    """llm.chat の progress コールバック。間引きながら途中経過を保存する。"""
    state = {"chars": 0, "at": 0.0}

    def write(content, think):
        total = len(base_body) + len(content or "") + len(think or "")
        now = time.time()
        if total - state["chars"] < 1000 and now - state["at"] < 2.0:
            return
        state["chars"] = total
        state["at"] = now
        try:
            save_partial(work, ch, label, base_body + (content or ""), think or "")
        except Exception:
            pass

    return write


def _save_backup(work, chapter, target_kind, text):
    """本文の前版を backups へ退避する（kind='backup'、章ごとに種別10件まで保持）。"""
    import datetime
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    ms = int((time.time() % 1) * 1000)
    fname = f"ch{chapter['number']:03d}_{target_kind}_{ts}-{ms:03d}.txt"
    save_artifact(work, chapter, "backup", fname, text)
    rows = db.q("SELECT * FROM artifacts WHERE work_id=? AND chapter_id=? AND kind='backup' "
                "ORDER BY id DESC", (work["id"], chapter["id"]))
    same = [r for r in rows if f"_{target_kind}_" in os.path.basename(r["path"])]
    for r in same[10:]:
        remove_work_file(r["path"])
        db.run("DELETE FROM artifacts WHERE id=?", (r["id"],))


def save_artifact(work, chapter, kind, filename, text):
    d = work_dir(work["slug"])
    sub = {"source": "source", "analysis": "source", "glossary": "source", "character": "source",
           "prompt": "prompts", "draft": "drafts", "state": "states", "think": "thinking",
           "summary": "summaries", "revised": "revised", "final": "final", "log": "logs",
           "plan": "plans", "rev_outline": "plans", "backup": "backups",
           "check": "checks"}[kind]
    path = os.path.join(d, sub, filename)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # 本文（draft/final/revised）を上書きする前に、前版を自動で残す
    if kind in ("draft", "final", "revised") and chapter is not None and os.path.isfile(path):
        try:
            old = read_text(path)
        except OSError:
            old = None
        if old is not None and old != text:
            _save_backup(work, chapter, kind, old)
    write_text_atomic(path, text)
    new_id = db.run(
        "INSERT INTO artifacts(work_id, chapter_id, kind, path, created_at) VALUES(?,?,?,?,?)",
        (work["id"], chapter["id"] if chapter else None, kind, path, db.now()),
    )
    # 同一 path の旧行は、ファイルが上書き方式で最新版しか指せないため
    # 整理する（#7 の (a) 案）。順序は「書く→INSERT→旧行を消す」で、
    # 途中で落ちても一覧から消えないようにする。plan は版数表示が
    # 旧行数に依存する旧データがあるため、先に版数を書き戻す。
    if kind == "plan" and chapter is not None:
        preserve_plan_versions(work, chapter)
    db.run("DELETE FROM artifacts WHERE path=? AND id<>?", (path, new_id))
    return path


def migrate_artifact_rows():
    """同一 path に複数行ある artifacts を、最新行だけ残して整理する（#7）。

    起動時と復元後に冪等に実行する。plan は旧行を消す前に版数を書き戻す。
    """
    paths = db.q("SELECT path, MAX(id) AS keep_id FROM artifacts "
                 "GROUP BY path HAVING COUNT(*) > 1")
    for r in paths:
        keep = db.one("SELECT * FROM artifacts WHERE id=?", (r["keep_id"],))
        if keep and keep["kind"] == "plan" and keep["chapter_id"] is not None:
            w = db.one("SELECT * FROM works WHERE id=?", (keep["work_id"],))
            ch = db.one("SELECT * FROM chapters WHERE id=?", (keep["chapter_id"],))
            if w and ch:
                preserve_plan_versions(w, ch)
        db.run("DELETE FROM artifacts WHERE path=? AND id<?",
               (r["path"], r["keep_id"]))


def latest_artifact(work_id, chapter_id, kind):
    return db.one(
        "SELECT * FROM artifacts WHERE work_id=? AND chapter_id IS ? AND kind=? ORDER BY id DESC LIMIT 1",
        (work_id, chapter_id, kind),
    )


# 素材アップロードのサイズ上限（バイト）。環境変数 UPLOAD_MAX_BYTES で変更可（#10）
UPLOAD_MAX_BYTES = int(os.environ.get("UPLOAD_MAX_BYTES", str(10 * 1024 * 1024)))


# 章数・章番号の上限（#25）。環境変数 MAX_CHAPTERS で変更可
MAX_CHAPTERS = int(os.environ.get("MAX_CHAPTERS", "300"))

# 素材ファイル名の上限（UTF-8 のバイト数）。多くのファイルシステムの上限は
# 255 バイトで、日本語は1文字3バイトのため、文字数ではなくバイト数で切る（#25）
SOURCE_NAME_MAX_BYTES = 180


def _reserved_source_name(name) -> bool:
    """素材と同じ source/ にアプリ自身が書き込むファイル名か（#78）。"""
    n = name.lower()
    return n == "analysis.txt" or n.startswith(("glossary_", "character_"))


def _move_reserved_sources(work):
    """予約名のまま登録済みの素材を改名し、解析結果などに上書きされないようにする（#78）。

    並び順（行の ID）は本文の連結順なので変えず、ファイル名とパスだけを変える。
    「複製→行の更新→元を削除」の順で行い、途中で落ちても行の指す素材が必ず残る。
    """
    for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source'", (work["id"],)):
        folder, name = os.path.split(a["path"])
        if not (_reserved_source_name(name) and within_works(a["path"]) and os.path.isfile(a["path"])):
            continue
        new = os.path.join(folder, safe_source_name(name))
        n = 2
        while os.path.exists(new) or db.one("SELECT id FROM artifacts WHERE path=?", (new,)):
            new = os.path.join(folder, safe_source_name(f"source{n}_{name}"))
            n += 1
        try:
            shutil.copy2(a["path"], new)
            db.run("UPDATE artifacts SET path=? WHERE id=?", (new, a["id"]))
        except Exception:
            remove_work_file(new)  # 書きかけの複製を残さない（元の素材と行はそのまま）
            raise
        remove_work_file(a["path"])


def migrate_reserved_sources():
    """全作品の予約名の素材を改名する（#78）。起動時と復元後に冪等に実行する。

    失敗した作品があっても起動・復元は止めない（素材は元のまま残り、次の機会に再試行する）。
    """
    for w in db.q("SELECT DISTINCT work_id AS id FROM artifacts WHERE kind='source'"):
        try:
            _move_reserved_sources(w)
        except Exception:
            traceback.print_exc()


def safe_source_name(filename) -> str:
    """アップロードされた素材のファイル名を、保存に使える安全な名前にする（#25）。

    従来の文字種の置換（英数字・日本語・`.`・`-` 以外は `_`）は維持し、
    さらに「`.` だけ」の名前（`..` など）は ValueError、先頭の `.`
    は `_` に替え（隠しファイルにしない）、長すぎる名前は拡張子を残して
    バイト数で切り詰める。アプリ自身が使う名前（analysis.txt など）は、解析結果や
    用語メモに上書きされて素材が消えるため、先頭に `source_` を付ける（#78）。
    """
    name = re.sub(r"[^\w.\-]+", "_", filename or "source.txt")
    # 拒否するのは「ドットだけ」（`.`・`..` など）に限る。記号だけの名前（★★ → `_`）は
    # 修正前どおり保存できるようにする（Grok レビュー）
    if not name.strip("."):
        raise ValueError("素材ファイルの名前が不正です（ファイル名を付け直してください）")
    if name.startswith("."):
        name = "_" + name[1:]
    if _reserved_source_name(name):
        name = "source_" + name
    if len(name.encode("utf-8")) > SOURCE_NAME_MAX_BYTES:
        stem, ext = os.path.splitext(name)
        if len(ext.encode("utf-8")) > 16:
            stem, ext = name, ""
        budget = SOURCE_NAME_MAX_BYTES - len(ext.encode("utf-8"))
        stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        name = stem + ext
    return name


def valid_chapter_number(n) -> bool:
    """章数・章番号として受け付ける範囲か（1〜MAX_CHAPTERS・#25）。"""
    try:
        return 1 <= int(n) <= MAX_CHAPTERS
    except (TypeError, ValueError, OverflowError):
        return False


def decode_upload(raw: bytes):
    """アップロードされた素材 TXT を文字列にする（#10）。

    utf-8-sig（厳密。BOM は取り除かれる）→ cp932（厳密）の順に試し、
    どちらでも読めなければ ValueError。戻り値は (本文, 判定した文字コード名)。
    保存側は UTF-8 に統一されているため、ここで変換まで済ませる。
    """
    try:
        return raw.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp932"), "cp932"
    except UnicodeDecodeError:
        raise ValueError(
            "素材ファイルの文字コードを判定できませんでした"
            "（対応形式：UTF-8 / Shift_JIS）")


def read_text(path, limit=None):
    """作品フォルダ内のテキストを読む。範囲外のパスは読まずに空文字を返す（#26）。"""
    if not within_works(path):
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            t = f.read()
        return t[:limit] if limit else t
    except OSError:
        return ""


def is_fanfic(work):
    return int(work.get("fanfic") or 0) == 1


def is_continuation(work):
    """続き作品：読み込んだ文書を第0章として読み込み、生成は第1章から始める。"""
    return int(work.get("continuation") or 0) == 1


def web_search_on(work):
    """全体設定とワークスペース別トグルの両方がONのときだけWeb検索する。"""
    if db.get_setting("web_search_enabled", "1") == "0":
        return False
    v = work.get("web_search")
    return (1 if v is None else int(v)) == 1


def work_mode(work):
    """switch＝モデル切替あり（1次→切替→2次）／ thread＝切替なし・章ごとスレッドで完結。"""
    return work.get("mode") or "switch"


EROTIC_LEVELS = {4: "OFF", 0: "抑えめ", 1: "標準", 2: "強め", 3: "最強"}

_EROTIC_NOTES = {
    4: ("【描写レベル：OFF】本作は全年齢向けです。性的な場面・描写は一切書かないでください。"
        "恋愛要素がある場合も、キスや抱擁などの穏やかな表現にとどめ、それ以上の暗示や"
        "省略表現（フェードアウトで匂わせる等）も使わないでください。"
        "計画段階でも、性的な場面は割り当てないでください。"),
    0: ("【描写レベル：抑えめ】性的な場面は控えめにしてください。直接的な性描写は避け、"
        "暗示や省略（フェードアウト）で表現し、場面は短く切り上げて物語の本筋を優先してください。"
        "計画段階でも、性的な場面の比重は低めにしてください。"),
    2: ("【描写レベル：強め】本作は成人向け（R-18）作品です（登場人物は全員成人）。"
        "性的な場面は積極的に盛り込み、描写は直接的かつ詳しく、途中で省略したり"
        "フェードアウトしたりせずに書き切ってください。計画段階では大半の章に性的な場面が"
        "入るよう配分し、本文では感覚や心理も含めて描写を厚くしてください。"),
    3: ("【描写レベル：最強】本作は成人向け（R-18）の官能小説です（登場人物は全員成人）。"
        "性的な描写が作品の中心です。ほぼ全編にわたって最も直接的・詳細な描写を、省略や"
        "フェードアウトなしで書き続けてください。計画段階では各章に性的な場面を必ず割り当て、"
        "本文の大きな割合を描写に使ってください。その上で、前章までと場面構成（場所・流れ・"
        "主導権・シチュエーション）を必ず変え、同じ展開や言い回しの繰り返しは避けてください。"),
}


def erotic_level(work, ch=None):
    """実効の描写レベル（R-18）：章の上書きがあればそれを、無ければ作品の既定値。

    1（標準）は従来どおりで、誘導文は差し込まない。
    """
    if ch is not None:
        v = ch.get("erotic_level")
        if v is not None:
            return int(v)
    v = work.get("erotic_level")
    return 1 if v is None else int(v)


def erotic_note(work, ch=None):
    """描写レベルの誘導文（標準では空＝従来動作）。"""
    return _EROTIC_NOTES.get(erotic_level(work, ch), "")


def sys_note(work, ch=None):
    """システムプロンプトに足す注意書き（二次創作・描写レベル）。

    ch を渡すと、その章の描写レベル上書きが効く。本文・計画など章単位の
    工程からは ch 付きで呼ぶこと。
    """
    parts = []
    if is_fanfic(work):
        parts.append("なお、本作は既存作品の二次創作です。登場するキャラクターは原作のキャラクターであり、"
                     "言い回し・立ち振る舞いは原作とキャラクター資料に沿わせてください。")
    en = erotic_note(work, ch)
    if en:
        parts.append(en)
    return "".join("\n" + p for p in parts)


def _can_drop_source(work, sources):
    """既存文書を省いてよいか（#141 レビュー）。

    続き物であること、解析結果の本文が空でないこと、解析のあとに文書が
    追加・差し替えされていないこと（最新の解析が最新の文書以降に作られていること）。
    """
    if not is_continuation(work):
        return False
    a = db.one("SELECT * FROM artifacts WHERE work_id=? AND kind='analysis' ORDER BY id DESC LIMIT 1",
               (work["id"],))
    if not a:
        return False
    try:
        if not read_text(a["path"]).strip():
            return False
    except OSError:
        return False
    newest_source = max(float(s["created_at"] or 0) for s in sources)
    return float(a["created_at"] or 0) >= newest_source


def drop_source_after_analysis():
    """続き物で、解析結果があるときは既存文書の全文を載せない設定（#97 D）。既定は OFF。"""
    return db.get_setting("drop_source_after_analysis", "0") == "1"


def settings_text(work, ctx=None, ch=None, omit_source=False):
    """設定資料一式。描写レベルの誘導文も、user 側に効かせるためここに含める。

    sys_note と同じく、章単位の工程からは ch 付きで呼ぶこと。作品の既定値のまま
    入れると、章の上書きと食い違う指示が同じプロンプトに並ぶ（#72）。
    """
    parts = [work["settings"] or ""]
    if is_fanfic(work):
        parts.append("【二次創作】本作は既存作品の二次創作です。キャラクターの言動は原作準拠を意識してください。")
    en = erotic_note(work, ch)
    if en:
        parts.append(en)
    for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='analysis' ORDER BY id", (work["id"],)):
        parts.append("【初期文書解析】\n" + read_text(a["path"]))
    for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='glossary' ORDER BY id", (work["id"],)):
        parts.append("【用語メモ】\n" + read_text(a["path"]))
    for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='character' ORDER BY id", (work["id"],)):
        parts.append("【キャラクター資料】\n" + read_text(a["path"]))
    sources = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (work["id"],))
    if omit_source and sources and drop_source_after_analysis() and _can_drop_source(work, sources):
        # 解析結果は上に載せてある。全文の代わりに、続きの直前にあたる末尾だけを残す。
        # 解析は文書の先頭側しか見ていないことがあるため、末尾は外さない（#141 レビュー）
        full = "\n\n".join(read_text(a["path"]) for a in sources)
        keep = tail_chars()
        if len(full) > keep:
            parts.append("【既存文書（第0章）の末尾】\n"
                         "既存文書の全文は、初期文書解析の結果があるため省略し、末尾だけを載せています。"
                         "生成する章は既存文書の続きとして新しい内容にしてください。"
                         "この末尾の内容を、そのまま、あるいは要約・再構成して新しい章として繰り返してはいけません。\n"
                         + full[-keep:])
            sources = []
    for a in sources:
        parts.append("【既存文書（第0章）】\n"
                     "以下は、ユーザーがアップロードした既に書かれた前文です。文体と設定の参照用であり、"
                     "生成する章はこの続きとして新しい内容にしてください。この文書の内容を、そのまま、"
                     "あるいは要約・再構成して新しい章として繰り返してはいけません。\n"
                     + read_text(a["path"]))
    return "\n\n".join(p for p in parts if p)[:ctx_budget_chars(ctx)]


def outlines_text(work):
    out = []
    for ch in db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],)):
        out.append(f"第{ch['number']}章 {ch['title']}\n{ch['outline']}")
    return "\n\n".join(out)


def summaries_text(work, upto_number):
    out = []
    for ch in db.q("SELECT * FROM chapters WHERE work_id=? AND number<? ORDER BY number",
                   (work["id"], upto_number)):
        a = latest_artifact(work["id"], ch["id"], "summary")
        if a:
            out.append(f"第{ch['number']}章：{read_text(a['path'])}")
    return "\n".join(out)


def prev_tail(work, number):
    n = tail_chars()
    if number <= 1:
        srcs = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (work["id"],))
        if srcs:
            return read_text(srcs[-1]["path"])[-n:]
        return ""
    prev = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?", (work["id"], number - 1))
    if not prev:
        return ""
    a = latest_artifact(work["id"], prev["id"], "draft")
    return read_text(a["path"])[-n:] if a else ""


def current_state(work, before_number=None):
    """状態チェーン：指定章の開始時点の状態を返す。

    その章より前の章のうち、最も大きい番号の章の「終了状態」。なければ初期状態
    （初期文書解析から作った文書終了時点の状態）。before_number=None なら最新章の終了状態。
    状態は章ごとに受け渡され、章の途中で勝手に変わらないよう生成の文脈に必ず入れる。
    """
    rows = db.q(
        "SELECT a.path AS path, c.number AS number FROM artifacts a "
        "JOIN chapters c ON a.chapter_id = c.id "
        "WHERE a.work_id=? AND a.kind='state' ORDER BY c.number DESC, a.id DESC",
        (work["id"],))
    for r in rows:
        if before_number is None or r["number"] < before_number:
            return read_text(r["path"])
    init = latest_artifact(work["id"], None, "state")
    return read_text(init["path"]) if init else ""


def chapter_end_state(work, ch):
    a = latest_artifact(work["id"], ch["id"], "state")
    return read_text(a["path"]) if a else ""


def update_state(work, ch, body, prev_state):
    """章本文から、その章の終了状態（次の章へ渡す状態）を作る。"""
    new_state = llm.chat(
        "auto", prompts.STATE_UPDATE_SYSTEM,
        prompts.STATE_UPDATE_USER.format(
            prev_state=prev_state or "（物語の開始前。状態はまだありません）",
            number=ch["number"], title=ch["title"], text=body),
        max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
        temperature=temperature(), phase=f"第{ch['number']}章 状態（状態チェーン）を更新中")
    save_artifact(work, ch, "state", f"ch{ch['number']:03d}_state.txt", new_state)
    _sync_plan_from_body(work, ch, new_state)
    return new_state


def _sync_plan_from_body(work, ch, actual_state):
    """生成した本文から作った実績の終了状態を、展開計画側にも同期する。

    当該章の計画の「章終了時の状態」「次章開始状態」を実績で置き換え、
    次章の計画の「章開始時の状態」も実績に合わせる。本文で計画外に
    追加された内容の帰結も、状態として計画に反映される。
    """
    sections = get_plan(work, ch)
    if sections:
        prev = dict(sections)
        sections["章終了時の状態"] = actual_state
        sections["次章開始状態"] = actual_state
        _record_plan_sections(work, ch, prev, sections)
        save_artifact(work, ch, "plan", f"ch{ch['number']:03d}_plan.txt", plan_to_text(sections))
    nxt = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?",
                 (work["id"], ch["number"] + 1))
    if nxt:
        nsec = get_plan(work, nxt)
        if nsec:
            nprev = dict(nsec)
            nsec["章開始時の状態"] = actual_state
            _record_plan_sections(work, nxt, nprev, nsec)
            save_artifact(work, nxt, "plan", f"ch{nxt['number']:03d}_plan.txt", plan_to_text(nsec))


def save_think(work, ch):
    """直前の本文生成の thinking を成果物として残す（章ページで表示する）。"""
    think = (llm.LAST_THINKING.get() or "").strip()
    if think:
        save_artifact(work, ch, "think", f"ch{ch['number']:03d}_think.txt", think)


def save_loop_log(work, ch, stage_label, err):
    """生成ループによる異常終了のログを成果物（kind=log）として保存する。

    成果物欄と章ページから開いて状況確認できるようにするためのもの。
    ループした本文そのものは成果物（draft/final）にせず、このログ末尾に
    抜粋としてだけ残す。
    """
    import datetime
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ch_label = f"第{ch['number']}章 {ch['title']}" if ch else "（章なし）"
    lines = [
        "# 異常終了ログ（生成ループ検出）",
        f"日時：{now}",
        f"作品：{work['title']}",
        f"章：{ch_label}",
        f"工程：{stage_label}",
        f"使用モデル：{llm.loaded_model() or '不明'}",
        f"検出対象：{err.where}",
        f"繰り返し単位（抜粋）：{err.unit[:200]}",
        f"推定繰り返し回数：約{err.repeats}回",
        f"検出時点の累積文字数：{err.chars}文字（本文{len(err.content_text)}文字／thinking {len(err.think_text)}文字）",
        "",
        "この工程は異常終了しました。ループしたテキストは本文の成果物として保存していません。",
        "状況確認のため、ループしたテキストの末尾抜粋を以下に残します。工程を再実行してください。",
        "",
        "## ループした本文（末尾2000字）",
        err.content_text[-2000:] or "（本文はまだ出力されていませんでした）",
        "",
        "## ループした thinking（末尾2000字）",
        err.think_text[-2000:] or "（thinking はありませんでした）",
    ]
    fname = f"ch{ch['number']:03d}_loop.txt" if ch else "loop.txt"
    path = save_artifact(work, ch, "log", fname, "\n".join(lines))
    err.saved_log = True
    return path


def set_stage(work_id, stage):
    db.run("UPDATE works SET stage=?, updated_at=? WHERE id=?", (stage, db.now(), work_id))


# work_job / work_range がジョブ登録前に状態を変える工程（#83）
_STAGE_CHANGING_KINDS = frozenset({
    "analyze", "outline", "generate_chapters", "generate_thread",
    "revise_all", "range_generate",
})
# 取り消し前の状態が残っていないときの戻し対象。wait_model は 1次出力後の
# 停止状態でもあるので、ここには入れない
_FALLBACK_RESTORE_STAGES = frozenset({
    "analyzing", "outlining", "generating", "revising",
})


def _stage_before_key(work_id):
    return f"work:{work_id}:stage_before_job"


def remember_stage_before_job(work_id):
    """ジョブ登録前の作品状態を覚える（#83）。

    すでに待機・実行中のジョブがあるあいだは、最初に変える前の状態を残す。
    """
    key = _stage_before_key(work_id)
    if db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('queued','running') LIMIT 1",
              (work_id,)):
        if db.one("SELECT key FROM settings WHERE key=?", (key,)):
            return
    w = db.one("SELECT stage FROM works WHERE id=?", (work_id,))
    if not w:
        return
    db.set_setting(key, w["stage"] or "draft")


def progress_stage(work_id):
    """成果物と章の状態から、作品の進み具合を返す。

    待機中ジョブの取り消し後に、ジョブ登録前へ変えた「生成中」などを戻すときに使う。
    """
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='final' LIMIT 1", (work_id,)):
        return "done"
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='draft' LIMIT 1", (work_id,)):
        return "body_ready"
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='plan' LIMIT 1", (work_id,)):
        return "plans_ready"
    if db.one("SELECT id FROM chapters WHERE work_id=? AND number>=1 AND outline<>'' LIMIT 1",
              (work_id,)):
        return "outline_review"
    if db.one("SELECT id FROM artifacts WHERE work_id=? AND kind='analysis' LIMIT 1", (work_id,)):
        return "analyzed"
    return "draft"


def restore_stage_if_idle(work_id, job_kind=None):
    """待機中ジョブの取り消し後、実行中・待機中が無ければ状態を戻す（#83）。

    work_job / work_range はジョブ登録前に作品の状態を変える。待機中の取り消しでは
    ワーカーが動かないため、状態が「生成中」などのまま残っていた。状態を変えた
    工程の取り消しのときだけ、登録前に覚えた状態へ戻す。実行中ジョブの停止は
    ワーカー側が cancelled にするので、ここでは触らない。
    """
    if job_kind is not None and job_kind not in _STAGE_CHANGING_KINDS:
        return
    if db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('queued','running') LIMIT 1",
              (work_id,)):
        return
    key = _stage_before_key(work_id)
    saved = db.one("SELECT value FROM settings WHERE key=?", (key,))
    if saved:
        set_stage(work_id, saved["value"] or "draft")
        db.run("DELETE FROM settings WHERE key=?", (key,))
        return
    w = db.one("SELECT stage FROM works WHERE id=?", (work_id,))
    if not w or (w["stage"] or "draft") not in _FALLBACK_RESTORE_STAGES:
        return
    set_stage(work_id, progress_stage(work_id))


def set_chapter_status(chapter_id, status):
    db.run("UPDATE chapters SET status=? WHERE id=?", (status, chapter_id))
    if status not in ("generating", "revising"):
        mark_body_incomplete(chapter_id, False)  # 状態が確定したら印は不要


def mark_body_incomplete(chapter_id, incomplete=True):
    """本文が未完成（生成の途中）の印を付ける・外す。

    下書きは書き足しの途中や状態・要約の作成前にも保存されるため、下書きの有無だけ
    では完成したか判断できない。失敗・再起動の後に reset_stuck_chapters がこの印を見る。
    """
    key = f"body_incomplete:{chapter_id}"
    if incomplete:
        db.set_setting(key, "1")
    else:
        db.run("DELETE FROM settings WHERE key=?", (key,))


def body_incomplete(chapter_id):
    return db.get_setting(f"body_incomplete:{chapter_id}", "") == "1"


def work_min_chars(work):
    """章の最低文字数（作品ごとの指定）。0 は指定なし。"""
    try:
        return int(work.get("min_chars") or 0)
    except (TypeError, ValueError):
        return 0


def min_chars_note(work):
    m = work_min_chars(work)
    return f"長さの指定：この章は最低{m}文字以上で書いてください。" if m > 0 else ""


def chapter_chars(work_id, chapter_id):
    """章の現在文字数（final があれば final、なければ draft）。UI 表示用。"""
    for kind in ("final", "draft"):
        a = latest_artifact(work_id, chapter_id, kind)
        if a:
            return len(read_text(a["path"]))
    return 0


def ensure_min_chars(job, work, ch, body, progress=None):
    """本文が最低文字数に届くまで、続きを自動で書き足す。

    v1.12 で仕様変更：従来は最大5回で打ち切り、届かなくてもそのまま
    「生成済み／完成」にしていたため、最低2万字でも1万字程度で完了して
    しまった（1回の書き足しで得られるのは実測1,000〜2,000字程度）。
    - 回数上限は目標から見積もる（1,000字あたり1回＋余裕、下限10回・上限30回）
    - 各回に「今回書き足す最低文字数（不足分と3,000字の小さい方）」を明示し、
      届くまでは章を終わらせないよう指示する
    - 書き足しが進まなくなった（300字未満が2回連続）ら打ち切る
    - それでも届かなければ、下書きを保存し、章を再実行可能な状態に戻して
      エラーにする（完成扱いにしない）。停止時は JobCancelledError で中断する
      （生成中の呼び出し内でも llm 側の CANCEL_CHECK により接続ごと切れる）。
    """
    target = work_min_chars(work)
    if target <= 0:
        return body
    max_rounds = min(30, max(10, -(-target // 1000)))
    rounds = 0
    stalls = 0
    while len(body) < target and rounds < max_rounds:
        if _cancelled(job):
            raise llm.JobCancelledError("ユーザーにより停止されました")
        rounds += 1
        need = target - len(body)
        base_snapshot = body
        try:
            extra = llm.chat(
                "auto", prompts.CONTINUE_SYSTEM + sys_note(work, ch),
                prompts.CONTINUE_USER.format(
                    settings=settings_text(work, ch=ch),
                    outlines=outlines_text(work),
                    summaries=summaries_text(work, ch["number"]),
                    forbidden=forbidden_scope_text(work, ch),
                    tail=body[-2500:],
                    current=len(body), target=target,
                    need=need, round_min=min(need, 3000)),
                max_tokens=body_max_tokens(),
                temperature=temperature(),
                progress=(lambda c, t, _b=base_snapshot: progress(_b + (c or ""), t))
                if progress else None, body=True, phase=f"第{ch['number']}章 本文を書き足し中")
        except llm.EmptyBodyError:
            extra = ""  # 書き足しが空：進まなかった回として数える（失敗にはしない・#47）
        extra = (extra or "").strip()
        if extra:
            body = body.rstrip() + "\n" + extra
            mark_body_incomplete(ch["id"])  # 途中保存。この後に落ちても完成扱いにしない
            save_artifact(work, ch, "draft", f"ch{ch['number']:03d}.txt", body)
        if len(extra) < 300:
            stalls += 1
            if stalls >= 2:
                break
        else:
            stalls = 0
    if len(body) < target:
        save_artifact(work, ch, "draft", f"ch{ch['number']:03d}.txt", body)
        msg = (f"第{ch['number']}章が最低文字数に届きませんでした"
               f"（{len(body)} / {target}文字、書き足し{rounds}回で打ち切り）。"
               "完成扱いにせず下書きを保存しました。工程を再実行してください。")
        add_notice(work, msg)
        set_chapter_status(ch["id"], "outlined")
        raise RuntimeError(msg)
    return body


# ---------- 工程 ----------

def do_analyze(job, work):
    """初期文書解析：アップロード済み文書を読み、続き生成の基礎資料を作る。"""
    _move_reserved_sources(work)
    srcs = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (work["id"],))
    if not srcs:
        raise RuntimeError("解析する文書がありません。先に Txt 等のファイルをアップロードしてください。")
    text = "\n\n".join(read_text(a["path"]) for a in srcs)
    text = text[:max(ctx_budget_chars() * 2, 12000)]
    result = llm.chat(
        "auto", prompts.ANALYSIS_SYSTEM + sys_note(work),
        prompts.ANALYSIS_USER.format(text=text),
        max_tokens=design_max_tokens(),
        temperature=temperature(), phase="文書を解析中")
    save_artifact(work, None, "analysis", "analysis.txt", result)
    state = llm.chat(
        "auto", prompts.STATE_EXTRACT_SYSTEM + sys_note(work),
        prompts.STATE_EXTRACT_USER.format(analysis=result, text=text),
        max_tokens=design_max_tokens(),
        temperature=temperature(), phase="初期状態（状態チェーン）を抽出中")
    save_artifact(work, None, "state", "state_initial.txt", state)
    if is_continuation(work):
        _register_prologue_chapter(work, state)
    set_stage(work["id"], "analyzed")
    notify(f"【小説ハーネス】「{work['title']}」の初期文書解析が完了しました。解析結果と現在の状態が以降の生成に反映されます。")


def _register_prologue_chapter(work, state):
    """続き作品：読み込んだ文書を第0章として登録する（v1.42 で第1章から変更）。

    アップロード済み文書（source 全部）を第0章の本文（著者の完成文なので
    final として保存）し、解析で抽出した状態を第0章の終了状態として
    状態チェーンに載せる。生成は第1章から始まる。第0章は生成・作り直しの
    対象にしない（各生成ジョブの章選択から number>=1 で除外する）。
    """
    srcs = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (work["id"],))
    if not srcs:
        return
    text = "\n\n".join(read_text(a["path"]) for a in srcs)
    # v1.40 で第1章として登録された既存文書は第0章へ付け替える（移行）
    legacy = db.one("SELECT * FROM chapters WHERE work_id=? AND number=1 AND title='既存文書'",
                    (work["id"],))
    if legacy and not db.one("SELECT id FROM chapters WHERE work_id=? AND number=0", (work["id"],)):
        db.run("UPDATE chapters SET number=0 WHERE id=?", (legacy["id"],))
    ch = db.one("SELECT * FROM chapters WHERE work_id=? AND number=0", (work["id"],))
    if not ch:
        cid = db.run("INSERT INTO chapters(work_id, number, title, outline, status) "
                     "VALUES(?,0,'既存文書','','generated')", (work["id"],))
        ch = db.one("SELECT * FROM chapters WHERE id=?", (cid,))
    save_artifact(work, ch, "final", "ch000.txt", text)
    save_artifact(work, ch, "state", "ch000_state.txt", state)


_KANJI_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _kanji_to_int(s):
    if s in _KANJI_NUM:
        return _KANJI_NUM[s]
    if "十" in s:
        a, _, b = s.partition("十")
        return (_KANJI_NUM.get(a, 1) if a else 1) * 10 + (_KANJI_NUM.get(b, 0) if b else 0)
    return None


_PARSE_ZW = {ord(c): None for c in "\u200b\u200c\u200d\ufeff"}
_PARSE_FW_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


def _parse_display_text(text):
    """パース前の正規化（#9）のうち、保存してよいものだけ：改行の統一とゼロ幅文字の除去。

    全角数字の半角化は見出し検出の写しにだけ行い（parse_outline_text）、
    保存する本文・タイトルはこの文字列から切り出す（文面を書き換えない）。
    """
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return t.translate(_PARSE_ZW)


def parser_retry_enabled():
    """形式崩れの自動再プロンプト（#9 第2段）の ON/OFF。既定 ON。"""
    return db.get_setting("parser_retry", "1") != "0"


_PARSE_CH_NUM = r"(\d+|[一二三四五六七八九十]+)"


def _parse_ch_num(s):
    """見出しの章番号（算用数字または漢数字）を数字の文字列にする。読めなければ None。"""
    if s.isdigit():
        return s
    n = _kanji_to_int(s)
    return str(n) if n else None


def parse_outline_text(text, expected=None):
    """概要テキストから (章番号, タイトル, 本文) を抽出する。形式の揺れに強くする。

    見出しは「行頭の第N章 タイトル」に限定する（markdown の # や字下げは許容）。
    本文中に現れる「第N章」への言及で章が割れて概要が化けるのを防ぐため。
    漢数字（第十章など）の見出しも数字と同じに扱い、混在しても取りこぼさない。
    【第N章】の括弧つき見出しも許容する。「1. タイトル」形式は、第N章の
    見出しが1つも無く、見つかった番号が 1..expected と完全一致する場合
    だけ採用する（本文中の番号付き箇条書きを章と誤認しないため・#9）。

    見出しの検出は正規化した写し（全角数字を半角化）で行い、タイトルと本文は
    正規化前の文字列から同じ位置で切り出す。概要の文面（「２０歳」など）や
    本文中の「第三章」への言及を書き換えずに保存するため。
    """
    disp = _parse_display_text(text)
    t = disp.translate(_PARSE_FW_DIGITS)  # 1文字→1文字なので disp と位置が一致する

    def _sections(matches, num_group, title_group):
        heads = [(m, _parse_ch_num(m.group(num_group))) for m in matches]
        heads = [(m, n) for m, n in heads if n]
        out = []
        for i, (m, n) in enumerate(heads):
            end = heads[i + 1][0].start() if i + 1 < len(heads) else len(t)
            title = disp[m.start(title_group):m.end(title_group)]
            out.append((n, title.strip("* 　"), disp[m.end():end].strip()))
        return out

    heads = list(re.finditer(
        r"^[ \t#＃>]*【?第" + _PARSE_CH_NUM + r"章】?[ 　:：]*(.*?)[ \t]*$", t, flags=re.M))
    out = _sections(heads, 1, 2)
    if out:
        return out
    if expected:
        nheads = list(re.finditer(r"^(\d+)[.．][ 　]+(.+?)[ \t]*$", t, flags=re.M))
        if [int(h.group(1)) for h in nheads] == list(range(1, expected + 1)):
            return _sections(nheads, 1, 2)
    # 行頭見出しが無い形式向けの従来フォールバック
    found = []
    for m in re.finditer(r"第" + _PARSE_CH_NUM + r"章[ 　]*(.*?)\n(.*?)(?=第(?:\d+|[一二三四五六七八九十]+)章|\Z)",
                         t, re.S):
        n = _parse_ch_num(m.group(1))
        if n:
            found.append((n, disp[m.start(2):m.end(2)], disp[m.start(3):m.end(3)]))
    if found:
        return found
    out = []
    lines = [(m, _parse_ch_num(m.group(1))) for m in
             re.finditer(r"^.*第" + _PARSE_CH_NUM + r"章[ 　]*(.*?)$", t, flags=re.M)]
    lines = [(m, n) for m, n in lines if n]
    for i, (m, n) in enumerate(lines):
        end = lines[i + 1][0].start() if i + 1 < len(lines) else len(t)
        body = disp[m.end():end]
        if body.strip():
            out.append((n, disp[m.start(2):m.end(2)], body))
    return out


def work_has_chapter_body(work_id):
    """第1章以降に本文（draft / revised / final）があるか。第0章の原稿は含めない。"""
    return db.one(
        "SELECT a.id FROM artifacts a "
        "JOIN chapters c ON a.chapter_id=c.id "
        "WHERE a.work_id=? AND c.number>=1 AND a.kind IN ('draft','revised','final') LIMIT 1",
        (work_id,)) is not None


def _archive_dropped_chapter_bodies(work, ch):
    """外れた章の draft / revised / final を、作品単位の前版へコピーする。

    ファイル名に時刻を入れ、同じ章が再び外れても前回の退避を上書きしない。
    """
    import datetime
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    ms = int((time.time() % 1) * 1000)
    n = int(ch["number"])
    for kind in ("final", "revised", "draft"):
        art = latest_artifact(work["id"], ch["id"], kind)
        if not art:
            continue
        try:
            body = read_text(art["path"])
        except OSError:
            body = ""
        if (body or "").strip():
            save_artifact(
                work, None, "backup",
                f"outline_removed_ch{n:03d}_{kind}_{ts}-{ms:03d}_{ch['id']}.txt",
                body)


def _cancel_queued_jobs_for_chapter(conn, work_id, chapter_id):
    """外れた章を指す待機中ジョブを取り消す。実行時に章が無い状態を残さない。"""
    rows = conn.execute(
        "SELECT id, payload FROM jobs WHERE work_id=? AND status='queued'",
        (work_id,)).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        if payload.get("chapter_id") == chapter_id:
            conn.execute(
                "UPDATE jobs SET status='cancelled', updated_at=? WHERE id=? AND status='queued'",
                (db.now(), row["id"]))


def save_outline_chapters(work, by_num):
    """各章概要を保存する。同じ番号の章は行を残して題名・概要だけ更新する。

    章IDが変わらないので、既存の本文・計画などの成果物は引き継がれる。
    新しい概要に無い章だけ削除し、その章の成果物は参照先が残らないよう片付ける。
    第0章（読み込んだ原稿）は触らない。
    同じ番号の章では status・本文・展開計画は旧概要のまま残す（#80 の方針）。
    """
    existing = {
        int(c["number"]): c
        for c in db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1", (work["id"],))
    }
    dropped = [ch for n, ch in existing.items() if n not in by_num]
    files_to_remove = []
    for ch in dropped:
        _archive_dropped_chapter_bodies(work, ch)
        for a in db.q("SELECT path, kind FROM artifacts WHERE chapter_id=?", (ch["id"],)):
            if a["kind"] != "backup":
                files_to_remove.append(a["path"])
    with db.transaction() as conn:
        for ch in dropped:
            # 章単位の既存前版はファイルを残し、作品単位へ付け替える
            conn.execute(
                "UPDATE artifacts SET chapter_id=NULL WHERE chapter_id=? AND kind='backup'",
                (ch["id"],))
            conn.execute("DELETE FROM artifacts WHERE chapter_id=?", (ch["id"],))
            conn.execute("DELETE FROM reviews WHERE chapter_id=?", (ch["id"],))
            conn.execute("DELETE FROM chapters WHERE id=?", (ch["id"],))
            for key in (
                    f"plan_sec_ver:{ch['id']}", f"body_ver:{ch['id']}",
                    f"rev_outline_notes:{ch['id']}", f"body_incomplete:{ch['id']}"):
                conn.execute("DELETE FROM settings WHERE key=?", (key,))
            _cancel_queued_jobs_for_chapter(conn, work["id"], ch["id"])
        for n in sorted(by_num):
            title, outline = by_num[n]
            title, outline = (title or "").strip(), (outline or "").strip()
            if n in existing:
                conn.execute(
                    "UPDATE chapters SET title=?, outline=? WHERE id=?",
                    (title, outline, existing[n]["id"]))
            else:
                conn.execute(
                    "INSERT INTO chapters(work_id, number, title, outline, status) "
                    "VALUES(?,?,?,?,'outlined')",
                    (work["id"], n, title, outline))
    for path in files_to_remove:
        remove_work_file(path)


def do_outline(job, work):
    """次章の内容：各章概要を一括生成する。"""
    try:
        run_term_check(work)
    except Exception:
        pass
    user = prompts.OUTLINE_USER.format(
        request=work["request"], settings=settings_text(work),
        source="", num_chapters=work["num_chapters"])
    if is_continuation(work):
        user += ("\n\n【重要】設定資料に含まれる既存文書は「第0章」として既に書かれた前文です。"
                 "第1章以降の概要は、その続きとして新しい出来事を進める内容にしてください。"
                 "既存文書の内容を第1章として要約・再構成しないでください。")
    text = llm.chat(
        "auto", prompts.OUTLINE_SYSTEM + sys_note(work), user,
        max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
        temperature=temperature(), phase="章概要を作成中")
    expected_n = None
    if (work.get("mode") or "switch") != "single":
        expected_n = int(work.get("num_chapters") or 0) or None
    found = parse_outline_text(text, expected=expected_n)
    # 形式が崩れて読めない場合は、形式を指定して再プロンプトする（#9 第2段、
    # 最大2回）。不足分の補完と合わせて回復系の呼び出しは合計3回までとし、
    # ここで一元管理する（Claude の指摘）。設定 parser_retry=0 で無効化できる。
    recovery = 0
    while not found and parser_retry_enabled() and recovery < 2:
        recovery += 1
        save_artifact(work, None, "log", "outline_failed.txt", text)
        heads = "\n".join(f"第{n}章 タイトル" for n in range(1, (expected_n or 1) + 1))
        retry_user = (user + "\n\n【重要】前回の出力は形式が崩れて読み取れませんでした。"
                      "前置きや説明は一切書かず、必ず次の見出しをこの順序で使って、"
                      "全章を同じ形式で列挙してください。\n" + heads)
        text = llm.chat(
            "auto", prompts.OUTLINE_SYSTEM + sys_note(work), retry_user,
            max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
            temperature=temperature(), phase=f"章概要を作成中（再試行{recovery}）")
        found = parse_outline_text(text, expected=expected_n)
    if not found:
        save_artifact(work, None, "log", "outline_failed.txt", text)
        raise RuntimeError(f"概要のパースに失敗しました（自動リトライ{recovery}回でも読み取れず。モデルの生出力を成果物のログに保存しました）")
    if (work.get("mode") or "switch") == "single":
        found = [(1, found[0][1], found[0][2])]  # 単章モードは最初の1章だけに絞る
    # 章番号を正規化する：モデルが目次と本編で同じ章を二重に出したり第0章を
    # 混ぜたりすると、そのまま INSERT すると UNIQUE 制約で落ちて、長時間の
    # 生成結果ごと失われる。同番号は本文の長い方を残し、第0章以下は捨てる。
    by_num = {}
    for num, title, body in found:
        n = int(num)
        if n < 1:
            continue
        if n not in by_num or len(body) > len(by_num[n][1]):
            by_num[n] = (title, body)
    if not by_num:
        save_artifact(work, None, "log", "outline_failed.txt", text)
        raise RuntimeError("概要のパースに失敗しました（第1章以降の章が読み取れず。モデルの生出力を成果物のログに保存しました）")
    # 章の不足チェック：出力が長さ制限で切れる・見出し形式が崩れる等で、
    # 指定章数の一部だけが落ちることがある（例：10章指定で後半の章が無い）。
    # 不足分だけを1回だけ生成し直して補完し、それでも揃わなければ
    # お知らせで不足を明示する（無言で章が欠けたままにしない）。
    if (work.get("mode") or "switch") != "single":
        expected = int(work.get("num_chapters") or 0)
        missing = [n for n in range(1, expected + 1) if n not in by_num]
        if missing and recovery < 3:
            recovery += 1
            have = "\n\n".join(f"第{n}章 {by_num[n][0]}\n{by_num[n][1]}" for n in sorted(by_num))
            repair_user = (user + "\n\n【不足分の補完】前回の出力では次の章の概要が読み取れませんでした："
                           + "、".join(f"第{n}章" for n in missing)
                           + "\n既に作成済みの章概要は下記のとおりです。これと矛盾しないように、"
                             "不足している章の概要だけを、必ず「第N章 タイトル」の見出し形式で出力してください"
                             "（作成済みの章は再出力しないでください）。\n\n# 作成済みの章概要\n" + have)
            text2 = llm.chat(
                "auto", prompts.OUTLINE_SYSTEM + sys_note(work), repair_user,
                max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
                temperature=temperature(), phase="不足した章概要を補完中")
            for num, title, body in parse_outline_text(text2):
                n = int(num)
                if n in missing and body.strip():
                    by_num[n] = (title, body)
            missing = [n for n in range(1, expected + 1) if n not in by_num]
            if missing:
                save_artifact(work, None, "log", "outline_partial.txt", text2)
        if missing:
            # 回復の上限に達して補完できなかった場合も、無言で欠かさない
            add_notice(work, f"第{'・'.join(str(n) for n in missing)}章の概要が生成できませんでした。"
                             "お手数ですが「次章の内容」を再実行してください。")
    _write_phase(work["id"], "章概要を保存中", "")
    try:
        save_outline_chapters(work, by_num)
    except Exception:
        # 保存に失敗しても生成結果はログに残す（再実行の参考・救済用）
        save_artifact(work, None, "log", "outline_failed.txt", text)
        raise
    set_stage(work["id"], "outline_review")
    notify(f"【小説ハーネス】「{work['title']}」の各章概要（次章の内容）ができました。確認と修正をお願いします。")


# ---------- 章の展開計画（全体章概要の後に章ごとに展開する） ----------
PLAN_SECTIONS = ["詳細概要", "章開始時の状態", "章終了時の目標状態", "章内容詳細", "章終了時の状態", "次章開始状態", "終了状態"]
# 追加指定つき再生成（do_regen_plan）が作り直す節（他は既存を保持する）
PLAN_REGEN_SECTIONS = ("章内容詳細", "章終了時の状態", "次章開始状態", "終了状態")
# 展開計画のプロンプトが要求する節（「終了状態」は旧形式の互換用で要求しない）。
# 「章開始時の状態」「次章開始状態」はモデルに書き写させず、コードで埋める（#97 B）。
# 欠落の通知と再試行時の見出し一覧に使うので、要求しない節はここに入れない。
PLAN_PROMPT_SECTIONS = ["詳細概要", "章終了時の目標状態", "章内容詳細", "章終了時の状態"]


def _plan_section_name(head):
    """節の見出し行を PLAN_SECTIONS の名前に解決する（#9）。解決できなければ None。

    【】の括弧・末尾のコロン・前後の空白を許容し、完全一致しない場合は
    編集距離1以内の候補が1つだけのときに限り表記ゆれとして採用する。
    """
    key = (head or "").strip().strip("【】").strip().rstrip("：:").strip()
    if key in PLAN_SECTIONS:
        return key
    cands = [name for name in PLAN_SECTIONS if _edit_distance_le1(key, name)]
    return cands[0] if len(cands) == 1 else None


def _plan_bare_headings(t):
    """「## 」の無い節見出し行（【節名】や「節名：」だけの行）を ## 形式にそろえる（#9）。"""
    out = []
    for line in t.split("\n"):
        s = line.strip()
        name = _plan_section_name(s) if s and not s.startswith("#") else None
        out.append(f"## {name}" if name else line)
    return "\n".join(out)


def parse_plan(text):
    """展開計画テキストを節ごとに分解する。

    節の見出し（PLAN_SECTIONS）以外の ## 見出しは、状態スナップショットが
    埋め込まれた場合の小見出し（## 物語の現在位置、## 登場人物の状態 など）
    なので、節の区切りではなく現在の節の本文として戻す。戻さないと
    「章終了時の状態」が冒頭の「# 現在の状態」だけで切れてしまう。
    見出しの表記ゆれ（全角の ＃＃・【】括弧・末尾コロン・1文字の誤字）は
    _plan_section_name で吸収する（#9）。

    節見出しに数字は含まれないため、全角数字の半角化はしない（改行の統一と
    ゼロ幅文字の除去だけ）。半角化すると、保存し直した計画の本文（「２０歳」
    など）が書き換わり、そのまま本文生成の指示に入ってしまう。
    """
    t = _plan_bare_headings(_parse_display_text(text))
    sections = {}
    current = None
    for p in re.split(r"^(?:##|＃＃)\s*", t, flags=re.M):
        if not p.strip():
            continue
        head, _, body = p.partition("\n")
        name = _plan_section_name(head)
        if name:
            current = name
            sections[current] = body.strip()
        elif current:
            sections[current] = (sections[current] + "\n## " + p.strip()).strip()
    return sections


def plan_to_text(sections):
    return "\n\n".join(f"## {name}\n{sections[name]}"
                       for name in PLAN_SECTIONS if sections.get(name))


def get_plan(work, ch):
    a = latest_artifact(work["id"], ch["id"], "plan")
    return parse_plan(read_text(a["path"])) if a else None


def _record_plan_sections(work, ch, prev_sections, new_sections):
    """計画の保存前に呼び、本文が変わった節だけ版数を数える（plan_sec_ver:<章ID>）。

    計画の再生成は節の一部だけを作り直す場合がある（追加指定つき再生成や
    本文からの実績同期）ため、計画全体の保存回数ではなく「その節の本文が
    変わった回数」を節ごとに記録し、画面の状態チップを節単位で出す材料にする。
    """
    try:
        vers = json.loads(db.get_setting(f"plan_sec_ver:{ch['id']}", "") or "{}")
    except ValueError:
        vers = {}
    changed = False
    for name in PLAN_SECTIONS:
        new = (new_sections.get(name) or "").strip()
        old = ((prev_sections or {}).get(name) or "").strip()
        if new and new != old:
            vers[name] = int(vers.get(name) or 0) + 1
            changed = True
    if changed:
        db.set_setting(f"plan_sec_ver:{ch['id']}", json.dumps(vers, ensure_ascii=False))


def plan_section_versions(chapter_id):
    """節ごとの版数（{節名: 版数}）。まだ記録が無ければ None（表示側で保存回数に代用）。"""
    raw = db.get_setting(f"plan_sec_ver:{chapter_id}", "")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def preserve_plan_versions(work, ch):
    """旧データ（plan_sec_ver 未記録）の章の版数を、現在の plan 行数で書き戻す（#7）。

    表示側は plan_sec_ver が無い章では plan の行数を版数の代用にしている。
    同一 path の旧行整理で行数が減る前に、現在の件数を節ごとの版数として
    記録しておくことで、整理後も版数表示が巻き戻らないようにする。冪等。
    呼び出しは、旧行を消す場所（save_artifact と migrate_artifact_rows）に
    一本化している（#18）。plan の行は章ごとに常に同一 path なので、
    複数行ある章は必ず移行の対象になり、起動時・復元後の移行が先に走る。
    """
    if plan_section_versions(ch["id"]) is not None:
        return
    row = db.one("SELECT COUNT(*) AS c FROM artifacts WHERE work_id=? "
                 "AND chapter_id=? AND kind='plan'", (work["id"], ch["id"]))
    total = row["c"] if row else 0
    if total <= 1:
        return
    a = latest_artifact(work["id"], ch["id"], "plan")
    sections = parse_plan(read_text(a["path"])) if a else {}
    vers = {name: total for name in PLAN_SECTIONS
            if (sections.get(name) or "").strip()}
    if vers:
        db.set_setting(f"plan_sec_ver:{ch['id']}",
                       json.dumps(vers, ensure_ascii=False))


def bump_body_version(chapter_id, kind):
    """本文の完成保存のたびに版数を数える（body_ver:<章ID> = {"draft": n, "final": n}）。

    書き足し（ensure_min_chars）の途中保存では数えず、完成として保存した
    回数だけを数える。画面の 生成済み／再生成済み／再々生成済み の材料。
    """
    try:
        vers = json.loads(db.get_setting(f"body_ver:{chapter_id}", "") or "{}")
    except ValueError:
        vers = {}
    vers[kind] = int(vers.get(kind) or 0) + 1
    db.set_setting(f"body_ver:{chapter_id}", json.dumps(vers))


def body_version(chapter_id, kind):
    """本文の版数（未記録なら 0。表示側では成果物があれば最低1として扱う）。"""
    raw = db.get_setting(f"body_ver:{chapter_id}", "")
    if raw:
        try:
            return int(json.loads(raw).get(kind) or 0)
        except ValueError:
            pass
    return 0


def plan_start_state(work, ch, chapters):
    """展開時の章開始状態：前章の計画の「次章開始状態」を最優先で引き継ぐ。"""
    if ch["number"] > 1:
        prev = next((c for c in chapters if c["number"] == ch["number"] - 1), None)
        if prev:
            pp = get_plan(work, prev)
            if pp and pp.get("次章開始状態"):
                return pp["次章開始状態"]
    return current_state(work, ch["number"]) or "物語の開始時点。キャラクタは初期状態にある。"


def _fill_plan_states(sections, start_state):
    """展開計画の「章開始時の状態」「次章開始状態」をコードで埋める（#97 B）。

    どちらもモデルに書き写させていた節で、「章開始時の状態」は入力した開始状態、
    「次章開始状態」は「章終了時の状態」と同じ内容と決めている。モデルが旧来の
    見出しで出力した場合も、ここで決めた内容に置き換える。
    start_state が None なら「章開始時の状態」は変えない（追加指定つき再生成で
    既存の開始状態を固定するため）。
    """
    if start_state is not None:
        sections["章開始時の状態"] = start_state
    end = (sections.get("章終了時の状態") or "").strip()
    if end:
        sections["次章開始状態"] = sections["章終了時の状態"]
    return sections


def _save_plan(work, ch, sections):
    _record_plan_sections(work, ch, get_plan(work, ch), sections)
    save_artifact(work, ch, "plan", f"ch{ch['number']:03d}_plan.txt", plan_to_text(sections))
    has_body = (latest_artifact(work["id"], ch["id"], "final")
                or latest_artifact(work["id"], ch["id"], "draft"))
    has_state = latest_artifact(work["id"], ch["id"], "state")
    if sections.get("章終了時の状態") and not (has_body and has_state):
        # 本文と state が揃っている章では、本文から作った実績を計画の予定で上書きしない（#77）。
        # 本文が無い章、または本文はあるが state がまだ無い章では、計画の終了状態を
        # 状態チェーンへ流す。計画ファイル側には「章終了時の状態」が残る。
        save_artifact(work, ch, "state", f"ch{ch['number']:03d}_state.txt",
                      sections["章終了時の状態"])


def _last_chapter_number(work, chapters):
    """最終章とみなす章番号。

    範囲生成では範囲より後の章がまだ無いので、今ある章の最大番号だけだと
    範囲の最後が最終章になる。予定章数（works.num_chapters）と今ある章の
    最大番号の大きい方を使う。単章モードは1章完結なので、今ある章の最大番号。
    一括概要で予定章が欠けた場合も、予定の最終章が無い限りどの章も最終章に
    しない（作品はまだ完結していない）。予定を超える章がある場合は、今ある
    章の最大番号を最終章とする。
    """
    existing = max(c["number"] for c in chapters)
    if (work.get("mode") or "switch") == "single":
        return existing
    planned = int(work.get("num_chapters") or 0)
    return max(planned, existing)


def _final_note(work, ch, chapters):
    return ("この章は物語の最終章です。「終了状態」の見出しも付けてください。"
            if ch["number"] == _last_chapter_number(work, chapters) else
            "この章は最終章ではありません。「終了状態」の見出しは付けないでください。")


def _ensure_final_state(work, ch, chapters, sections):
    """最終章の計画で「終了状態」の節が欠けていたら補完する。

    終了状態は計画出力の最後の節のため、モデル出力が長さ制限で切れたり
    モデルが見出しを落としたりすると欠けたまま保存され、画面で「未生成」に
    なる（パース検証は章内容詳細と章終了時の状態しか見ていない）。
    欠けていたら終了状態だけを専用に生成し直し、それでも得られなければ
    章終了時の状態で代用して、未生成のまま残さない。
    """
    if ch["number"] != _last_chapter_number(work, chapters):
        return sections
    if (sections.get("終了状態") or "").strip():
        return sections
    text = ""
    try:
        raw = llm.chat(
            "auto", prompts.FINAL_STATE_SYSTEM + sys_note(work, ch),
            prompts.FINAL_STATE_USER.format(
                settings=settings_text(work, ch=ch, omit_source=True), outlines=outlines_text(work),
                number=ch["number"], title=ch["title"],
                detail=sections.get("詳細概要", ""),
                content=sections.get("章内容詳細", ""),
                end_state=sections.get("章終了時の状態", "")),
            max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
            temperature=temperature(), phase=f"第{ch['number']}章 終了状態を作成中")
        text = (parse_plan(raw).get("終了状態") or "").strip()
        if not text:
            body = (raw or "").strip()
            body = re.sub(r"^##\s*終了状態\s*\n?", "", body).strip()
            if body and not body.startswith("## "):
                text = body
    except Exception:
        text = ""
    if not text:
        text = (sections.get("章終了時の状態") or "").strip()
    if text:
        sections["終了状態"] = text
    return sections


def do_expand_plans(job, work):
    """各章の展開：詳細概要・開始状態・内容詳細・終了状態・次章開始状態（最終章は終了状態）を章ごとに連鎖生成する。

    payload.from_number があれば、その章以降だけを再生成する（カスケード用）。
    開始状態は前章の「次章開始状態」を引き継ぐため、必ず章順に処理する。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    from_number = int(payload.get("from_number") or 1)
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    if not chapters:
        raise RuntimeError("先に各章概要を生成してください")
    for ch in chapters:
        if ch["number"] < max(from_number, 1):
            continue
        if _cancelled(job):
            return
        _expand_one_plan(work, ch, chapters)
    if payload.get("cascade"):
        db.set_setting(f"plan_pending:{work['id']}", "")
    set_stage(work["id"], "plans_ready")
    add_notice(work, "各章の展開計画を作成しました。章ごとに確認し、追加指定があれば当該章を再生成してください。")


def _expand_one_plan(work, ch, chapters):
    """1章分の展開計画（詳細概要・開始/終了状態・内容詳細）を生成して保存する。

    開始状態は plan_start_state（前章の計画の終了状態→状態チェーン→初期状態の
    順で引く）を使うため、全章連鎖生成と単独生成で同じ結果になる。
    """
    start_state = plan_start_state(work, ch, chapters)
    user = prompts.PLAN_EXPAND_USER.format(
        settings=settings_text(work, ch=ch, omit_source=True), outlines=outlines_text(work),
        number=ch["number"], title=ch["title"], outline=ch["outline"],
        start_state=start_state,
        final_note=_final_note(work, ch, chapters), notes_block="")
    text = llm.chat(
        "auto", prompts.PLAN_EXPAND_SYSTEM + sys_note(work, ch), user,
        max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
        temperature=temperature(), phase=f"第{ch['number']}章 展開計画を作成中")
    sections = parse_plan(text)
    # 必須の節（章内容詳細・章終了時の状態）が読めない場合は、形式を指定して
    # 再プロンプトする（#9 第2段、最大2回。設定 parser_retry=0 で無効化できる）
    recovery = 0
    while (not sections.get("章内容詳細") or not sections.get("章終了時の状態")) \
            and parser_retry_enabled() and recovery < 2:
        recovery += 1
        save_artifact(work, ch, "log", f"ch{ch['number']:03d}_plan_failed.txt", text)
        heads = "\n".join(f"## {name}" for name in PLAN_PROMPT_SECTIONS)
        text = llm.chat(
            "auto", prompts.PLAN_EXPAND_SYSTEM + sys_note(work, ch),
            user + "\n\n【重要】前回の出力は形式が崩れて読み取れませんでした。"
                   "前置きや説明は一切書かず、必ず次の見出しをこの順序で使ってください。\n" + heads,
            max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
            temperature=temperature(),
            phase=f"第{ch['number']}章 展開計画を作成中（再試行{recovery}）")
        sections = parse_plan(text)
    if not sections.get("章内容詳細") or not sections.get("章終了時の状態"):
        save_artifact(work, ch, "log", f"ch{ch['number']:03d}_plan_failed.txt", text)
        raise RuntimeError(f"第{ch['number']}章の展開計画のパースに失敗しました（自動リトライ{recovery}回。モデルの生出力を成果物のログに保存しました）")
    # 必須でない節の欠落は失敗にせず、欠落を明示して続行する（#9：部分成功）
    missing = [name for name in PLAN_PROMPT_SECTIONS
               if not (sections.get(name) or "").strip()]
    if missing:
        add_notice(work, f"第{ch['number']}章の展開計画で次の節が生成できませんでした："
                         f"{'・'.join(missing)}（生成できた節で続行します）")
    _fill_plan_states(sections, start_state)
    sections = _ensure_final_state(work, ch, chapters, sections)
    _save_plan(work, ch, sections)


def _edit_distance_le1(a, b):
    """編集距離が1以下なら True（表記ゆれ候補の検出用）。"""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    if len(a) > len(b):
        a, b = b, a
    i = j = diff = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
        else:
            j += 1
            diff += 1
            if diff > 1:
                return False
    return True


def do_final_check(job, work):
    """最終チェック：全章横断のプログラム検査＋モデルによる矛盾チェック。

    結果は成果物 kind='check'（final_check.txt）に保存する。
    """
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    bodies = {}
    for ch in chapters:
        art = (latest_artifact(work["id"], ch["id"], "final")
               or latest_artifact(work["id"], ch["id"], "draft"))
        if art:
            bodies[ch["number"]] = (ch, read_text(art["path"]), art["kind"])
    if not bodies:
        raise RuntimeError("チェックする本文がまだありません（先に本文を生成してください）。")
    lines = [f"最終チェック：{work['title']}", ""]
    counts = {n: len(t) for n, (_c, t, _k) in bodies.items()}
    avg = sum(counts.values()) / len(counts)
    lines.append("■ 章別文字数")
    for ch in chapters:
        n = ch["number"]
        if n in counts:
            mark = ""
            if counts[n] < avg * 0.6:
                mark = "（平均より大幅に少ない）"
            elif counts[n] > avg * 1.5:
                mark = "（平均より大幅に多い）"
            lines.append(f"第{n}章 {ch['title']}：{counts[n]:,}字{mark}（{bodies[n][2]}）")
        else:
            lines.append(f"第{n}章 {ch['title']}：本文なし（未生成）")
    # 複数の章に繰り返し現れるフレーズ（項目行は除く）
    seg_chapters = {}
    for n, (_c, t, _k) in bodies.items():
        segs = {s.strip() for s in re.split(r"[。！？\n「」『』]", t)
                if len(s.strip()) >= 12 and not llm._is_property_line(s.strip())}
        for s in segs:
            seg_chapters.setdefault(s, set()).add(n)
    repeated = sorted(((s, ns) for s, ns in seg_chapters.items() if len(ns) >= 3),
                      key=lambda x: -len(x[1]))[:10]
    lines.append("")
    lines.append("■ 複数の章に繰り返し現れるフレーズ（決め台詞の使いすぎ候補）")
    if repeated:
        for s, ns in repeated:
            lines.append(f"・「{s}」― {len(ns)}章に出現（第{'、'.join(str(x) for x in sorted(ns))}章）")
    else:
        lines.append("・目立つ繰り返しはありませんでした。")
    # 登場チェック：状態シートの見出し名と用語DBの語が本文に出ているか＋表記ゆれ候補
    names = set()
    # 章番号順で、状態を持つ最後の章の終了状態を使う（#81）。
    # 成果物 id の新しさで選ぶと、途中の章を再生成したときにその章の状態が渡る。
    state_text = current_state(work)
    names |= set(re.findall(r"【([^】]{1,20})】", state_text))
    # 用語DBは全作品共通。この作品の用語メモがある語だけを登場チェックする（#83）
    gloss_rows = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='glossary'",
                      (work["id"],))
    for g in db.q("SELECT term FROM glossary"):
        if glossary_artifacts_for(g["term"], gloss_rows):
            names.add(g["term"])
    if names:
        all_text = "\n".join(t for _c, t, _k in bodies.values())
        missing = [nm for nm in sorted(names) if all_text.count(nm) == 0]
        lines.append("")
        lines.append("■ 登場チェック（設定・状態・用語DBの名前）")
        if missing:
            for nm in missing:
                lines.append(f"・{nm}：本文に一度も登場しません")
        else:
            lines.append("・全ての名前が本文に登場しています。")
        ordered = sorted(nm for nm in names if len(nm) >= 2)
        pairs = [(a, b) for i, a in enumerate(ordered) for b in ordered[i + 1:]
                 if _edit_distance_le1(a, b)]
        if pairs:
            lines.append("■ 表記ゆれ候補（よく似た名前のペア）")
            for a, b in pairs[:10]:
                lines.append(f"・{a} ／ {b}")
    # モデルによる矛盾チェック
    check_text = llm.chat(
        "auto", prompts.FINAL_CHECK_SYSTEM + sys_note(work),
        prompts.FINAL_CHECK_USER.format(
            settings=settings_text(work),
            summaries=summaries_text(work, 10 ** 9) or "（要約なし）",
            state=state_text or "（状態シートなし）"),
        max_tokens=design_max_tokens(), temperature=temperature(), phase="最終チェック中")
    lines.append("")
    lines.append("■ 設定・あらすじとの矛盾チェック（モデル）")
    lines.append(check_text)
    save_artifact(work, None, "check", "final_check.txt", "\n".join(lines))
    add_notice(work, "最終チェックが完了しました。成果物の check（final_check.txt）を確認してください。")


def do_expand_plan_one(job, work):
    """この章のみの展開計画生成（全章連鎖の「2.5 各章を展開」の単独版）。"""
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("展開計画を作る章が見つかりません。")
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    _expand_one_plan(work, ch, chapters)


def do_plan_design(job, work):
    """この章の展開計画と生成指示書を両方作り直す（本文は変えない）。

    章ページの「この章の展開計画・生成指示書再生成」用。計画は現在の章概要から、
    指示書は通常の本文生成と同じ材料（設定・開始状態・要約・前章末尾＋欲しい内容）
    で作り直す。新しい章概要を反映した後に、計画と指示書をそろえるための導線。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("対象の章が見つかりません。")
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    _expand_one_plan(work, ch, chapters)
    design_prompt(work, ch, work["request"] or "")


def do_regen_plan(job, work):
    """追加指定による当該章の計画再生成：詳細概要と開始状態は固定し、内容詳細以降を作り直す。

    完了後は plan_pending に章番号を残し、作品ページで「OKなら次章以降を再生成」
    （カスケード）を押せるようにする。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=?", (payload["chapter_id"],))
    if not ch:
        raise RuntimeError("計画を再生成する章が見つかりません。")
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    sections = get_plan(work, ch)
    if not sections:
        raise RuntimeError("先に「各章を展開」を実行してください")
    notes = (payload.get("notes") or "").strip()
    text = llm.chat(
        "auto", prompts.PLAN_REGEN_SYSTEM + sys_note(work, ch),
        prompts.PLAN_REGEN_USER.format(
            settings=settings_text(work, ch=ch, omit_source=True),
            number=ch["number"], title=ch["title"],
            detail=sections.get("詳細概要", ""),
            start_state=sections.get("章開始時の状態", ""),
            notes=notes or "（追加指定なし：内容詳細以降を練り直す）",
            final_note=_final_note(work, ch, chapters)),
        max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
        temperature=temperature(), phase=f"第{ch['number']}章 展開計画を作り直し中")
    new = parse_plan(text)
    if not new.get("章内容詳細") or not new.get("章終了時の状態"):
        save_artifact(work, ch, "log", f"ch{ch['number']:03d}_plan_failed.txt", text)
        raise RuntimeError("再生成した計画のパースに失敗しました（モデルの生出力を成果物のログに保存しました）")
    for k in PLAN_REGEN_SECTIONS:
        if new.get(k):
            sections[k] = new[k]
    # 開始状態は固定のまま、「次章開始状態」を新しい「章終了時の状態」にそろえる（#97 B）
    _fill_plan_states(sections, None)
    sections = _ensure_final_state(work, ch, chapters, sections)
    _save_plan(work, ch, sections)
    db.set_setting(f"plan_pending:{work['id']}", str(ch["number"]))
    add_notice(work, f"第{ch['number']}章の展開計画を再生成しました。内容がOKなら「第{ch['number'] + 1}章以降を再生成」を押してください（開始状態が変わるため次章以降の計画が古くなっています）。")


def plan_instruction(work, ch):
    """本文生成の指示書へ差し込む展開計画テキスト（計画があれば）。"""
    sections = get_plan(work, ch)
    return ("\n\n【章の展開計画】\n" + plan_to_text(sections)) if sections else ""


def forbidden_scope_text(work, chapter):
    """「書いてはいけない範囲（次章の内容）」のテキストを組み立てる。

    本文が次章の内容へ踏み込むのを防ぐため、次章の概要を禁止範囲として明示する。
    次章の開始状態（この章の展開計画の「次章開始状態」）は「章終了時の状態」と
    同じ内容で、この章の到達点にあたる。そこへ至る出来事はこの章の担当なので
    禁止せず、「ここまで書いて、その先は書かない」境目として示す（#97）。
    """
    parts = []
    plan = get_plan(work, chapter)
    if plan and (plan.get("次章開始状態") or "").strip():
        parts.append("・次章は次の状態から始まります（この状態がこの章の到達点です。"
                     "ここへ至る出来事はこの章で書き、この状態より先の出来事は書かないでください）：\n"
                     + plan["次章開始状態"])
    nxt = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?",
                 (work["id"], chapter["number"] + 1))
    if nxt and (nxt["outline"] or "").strip():
        parts.append(f"・第{nxt['number']}章「{nxt['title']}」の概要（この章では書かないでください）：\n"
                     + nxt["outline"])
    if not parts:
        return ("（次章の指定はありません。それでも、この章の概要と展開計画の範囲を"
                "超えて物語を先へ進めないでください）")
    return "\n\n".join(parts)


def design_prompt(work, chapter, intent, use_tail=True):
    text = llm.chat(
        "auto", prompts.PROMPT_DESIGN_SYSTEM + sys_note(work, chapter),
        prompts.PROMPT_DESIGN_USER.format(
            settings=settings_text(work, ch=chapter),
            state=current_state(work, chapter["number"]),
            summaries=summaries_text(work, chapter["number"]),
            prev_tail=prev_tail(work, chapter["number"]) if use_tail else "",
            source="", intent=intent),
        max_tokens=design_max_tokens(),
        temperature=temperature(), phase=f"第{chapter['number']}章 生成指示書を作成中")
    save_artifact(work, chapter, "prompt", f"ch{chapter['number']:03d}.txt", text)
    return text


def _body_pass(job, work, chapters, thread=False):
    """本文生成の共通ループ：渡された章のうち未生成（outlined）のものを順に生成する。

    状態チェーンと要約まで更新する。推敲（2次修正・仕上げ）は行わない。
    完了したら True、取消で中断したら False を返す。
    """
    label = "生成" if thread else "1次出力"
    for ch in chapters:
        if _cancelled(job):
            return False
        if ch["status"] == "generated":
            continue
        set_chapter_status(ch["id"], "generating")
        mark_body_incomplete(ch["id"])  # 状態・要約まで終わるまでは未完成
        pw = progress_writer(work, ch, label)
        try:
            if thread:
                instruction = design_prompt(work, ch, work["request"], use_tail=False) + plan_instruction(work, ch)
            else:
                instruction = design_prompt(work, ch, work["request"]) + plan_instruction(work, ch)
            used_model = llm.current_model()
            prev_state = current_state(work, ch["number"])
            body = llm.chat(
                "auto", prompts.CHAPTER_SYSTEM + sys_note(work, ch),
                prompts.CHAPTER_USER.format(
                    instruction=instruction, settings=settings_text(work, ch=ch),
                    state=prev_state,
                    outlines=outlines_text(work),
                    summaries=summaries_text(work, ch["number"]),
                    prev_tail="" if thread else prev_tail(work, ch["number"]),
                    number=ch["number"], title=ch["title"], outline=ch["outline"],
                    forbidden=forbidden_scope_text(work, ch),
                    min_chars_note=min_chars_note(work)),
                max_tokens=body_max_tokens(),
                temperature=temperature(), progress=pw, body=True, phase=f"第{ch['number']}章 本文を生成中")
            save_think(work, ch)
            body = ensure_min_chars(job, work, ch, body, progress=pw)
            save_artifact(work, ch, "draft", f"ch{ch['number']:03d}.txt", body)
            bump_body_version(ch["id"], "draft")
            clear_partial(work, ch)
            db.set_setting(f"work:{work['id']}:draft_model", used_model)
            update_state(work, ch, body, prev_state)
            summary = llm.chat(
                "auto", prompts.SUMMARY_SYSTEM,
                prompts.SUMMARY_USER.format(number=ch["number"], title=ch["title"], text=body),
                max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
                temperature=temperature(), phase=f"第{ch['number']}章 要約を作成中")
            save_artifact(work, ch, "summary", f"ch{ch['number']:03d}.txt", summary)
            set_chapter_status(ch["id"], "generated")
        except llm.LoopDetectedError as e:
            save_loop_log(work, ch, label, e)
            clear_partial(work, ch)
            set_chapter_status(ch["id"], "outlined")
            raise
        except llm.JobCancelledError:
            clear_partial(work, ch)
            set_chapter_status(ch["id"], "outlined")
            raise
        except Exception:
            clear_partial(work, ch)
            raise
    return True


def do_generate_chapters(job, work):
    """1次出力：現在ロード中のモデルで各章本文を生成する（API準拠）。"""
    try:
        run_term_check(work)
    except Exception:
        pass
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 AND status IN ('outlined','generated') ORDER BY number",
                    (work["id"],))
    if not _body_pass(job, work, chapters):
        return
    set_stage(work["id"], "wait_model")
    notify(f"【小説ハーネス】「{work['title']}」の1次出力が終了しました（使用モデル：{llm.loaded_model()}）。"
           "2次修正に使うモデルへ切り替えてください。")


def _missing_state_message(work, number):
    """前章（number）の終了状態がない場合の案内文（お知らせ・エラー共用）。

    前章の行がある場合は、その章ページの「本文＋状態（再）生成」ボタンを
    名指しで案内する（ループ検出で止まって本文・状態が作られなかった場合の
    復旧手順がこれ）。第0章（読み込んだ文書）は文書解析が復旧手順になる。
    前章の行自体が無い場合は前半の生成を案内する。
    """
    if number == 0:
        return ("第0章（読み込んだ文書）の終了状態（キャラ表含む）がありません。"
                "先に「1. 続き読み込み」を実行して、文書の解析と終了状態の抽出をしてください。")
    prev = db.one("SELECT id FROM chapters WHERE work_id=? AND number=?", (work["id"], number))
    if prev:
        has_body = (latest_artifact(work["id"], prev["id"], "final")
                    or latest_artifact(work["id"], prev["id"], "draft"))
        if has_body:
            return (f"第{number}章の終了状態（キャラ表含む）がありません。"
                    f"第{number}章の本文はあるので、章ページで「本文＋状態（再）生成」を押して"
                    f"終了状態を作り直してください（展開計画から作り直す場合は「展開計画〜終了状態まで自動再生成」でも構いません）。")
        return (f"第{number}章の終了状態（キャラ表含む）がありません。"
                f"第{number}章の章ページで「本文＋状態（再）生成」を押して、"
                f"第{number}章の本文と終了状態を作ってください。")
    return (f"第{number}章の終了状態（キャラ表含む）がありません。"
            f"先に「前半を作成」などで第{number}章までの本文生成を完了してください。")


def _prev_end_state_exists(work, number):
    """number 章の生成に必要な前章（number-1）の終了状態（状態チェーン）があるか。"""
    if number <= 0:
        return True
    prev = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?", (work["id"], number - 1))
    if prev:
        return bool(chapter_end_state(work, prev))
    if number == 1:
        # 第0章レコードが無い第1章：続き作品は初期状態（文書解析）で代替できる。
        # 通常作品の第1章は状態なしで開始できる。
        return bool(current_state(work, 1)) if is_continuation(work) else True
    return False


def _range_one_outline(work, ch):
    """範囲生成用：1章分の概要を新規作成（または作り直し）して chapters を更新する。"""
    user = prompts.OUTLINE_RANGE_USER.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        state=current_state(work, ch["number"]),
        outlines=outlines_text(work), number=ch["number"])
    if is_continuation(work):
        user += ("\n\n【重要】設定資料に含まれる既存文書は「第0章」として既に書かれた前文です。"
                 "この章の概要は、その続きとして新しい出来事を進める内容にしてください。"
                 "既存文書の内容を要約・再構成しないでください。")
    text = llm.chat(
        "auto", prompts.OUTLINE_SYSTEM + sys_note(work, ch), user,
        max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
        temperature=temperature(), phase=f"第{ch['number']}章 概要を作成中")
    found = parse_outline_text(text)
    picked = None
    for num, title, body in found:
        if int(num) == int(ch["number"]):
            picked = (title, body)
            break
    if picked is None and found:
        picked = (found[0][1], found[0][2])
    if picked is None:
        save_artifact(work, ch, "log", f"ch{ch['number']:03d}_outline_failed.txt", text)
        raise RuntimeError("概要のパースに失敗しました（モデルの生出力を章の成果物ログに保存しました）")
    db.run("UPDATE chapters SET title=?, outline=? WHERE id=?",
           (picked[0].strip(), picked[1].strip(), ch["id"]))


def _do_range_regen(job, work, lo, hi):
    """範囲指定「指定章再生成」：範囲内の章を1章ずつ作り直す。

    章概要はそのまま使う。修正概要がある章はそれを参考にし（展開計画は
    修正概要を実効概要として作り直し、本文は章ページのステップ2と同じ
    修正概要フローで再生成）、無い章は詳細概要〜終了状態まで展開計画を
    作り直してから本文を再生成する（生成指示書も作り直す）。
    2次修正済み（final）の章も対象で、final は前版に残して1次出力に戻る。
    """
    all_chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number",
                        (work["id"],))
    for n in range(lo, hi + 1):
        if _cancelled(job):
            return
        ch = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?", (work["id"], n))
        if not ch:
            continue
        rev_art = latest_artifact(work["id"], ch["id"], "rev_outline")
        rev_text = read_text(rev_art["path"]).strip() if rev_art else ""
        if not rev_text and not (ch["outline"] or "").strip():
            _range_one_outline(work, ch)
            ch = db.one("SELECT * FROM chapters WHERE id=?", (ch["id"],)) or ch
        # 展開計画（詳細概要〜終了状態）を今の実効概要から作り直す
        ch_eff = {k: ch[k] for k in ch.keys()}
        if rev_text:
            ch_eff["outline"] = rev_text
        _expand_one_plan(work, ch_eff, all_chapters)
        # 本文の再生成（修正概要がある章はステップ2フロー、無い章は指示書も作り直す）
        if not rev_text:
            design_prompt(work, ch, work["request"] or "")
        notes = db.get_setting(f"rev_outline_notes:{ch['id']}", "") if rev_text else ""
        sub = dict(job)
        sub["payload"] = json.dumps(
            {"chapter_id": ch["id"], "use_rev_outline": bool(rev_text),
             "notes": notes, "with_state": True}, ensure_ascii=False)
        do_regen_chapter(sub, work)
    thread = (work.get("mode") or "switch") == "thread"
    if thread:
        set_stage(work["id"], "body_ready")
        notify(f"【小説ハーネス】「{work['title']}」の指定章再生成（第{lo}章〜第{hi}章）が終わりました（推敲なし）。"
               "仕上げは「4. 仕上げ修正のみ」ボタンで実行してください。")
    else:
        set_stage(work["id"], "wait_model")
        notify(f"【小説ハーネス】「{work['title']}」の指定章再生成（第{lo}章〜第{hi}章）の1次出力が終わりました。"
               "2次修正に使うモデルへ切り替えてください。")


def do_range_generate(job, work):
    """長編向け範囲生成：指定範囲の概要を1章ずつ作り、続けて本文（推敲なし）を作る。

    一括概要生成と違い1章ずつ刻むので、10章を超える長編でも一発生成の
    失敗（出力切れ・形式崩れ）が起きにくい。本文は1次出力までで止め、
    推敲（2次修正・仕上げ）は従来のボタンを別に押す前提。
    作り直し（redo）は章概要をそのまま（編集・反映済みの概要）使い、
    展開計画と本文を作り直す。概要が無い章は先に概要を作成する。
    payload: {from, to, redo, analyze_first}
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    lo = int(payload.get("from") or 1)
    hi = int(payload.get("to") or lo)
    redo = bool(payload.get("redo"))
    try:
        run_term_check(work)
    except Exception:
        pass
    if payload.get("analyze_first") and is_continuation(work):
        first = db.one("SELECT * FROM chapters WHERE work_id=? AND number=0", (work["id"],))
        if not first:
            do_analyze(job, work)
            work = db.one("SELECT * FROM works WHERE id=?", (work["id"],)) or work
    if redo and lo < 1:
        raise RuntimeError("第0章（読み込んだ文書）は作り直しの対象にできません")
    if lo >= 1 and not _prev_end_state_exists(work, lo):
        raise RuntimeError(_missing_state_message(work, lo - 1))
    if payload.get("regen"):
        _do_range_regen(job, work, lo, hi)
        return
    # --- 概要を1章ずつ（無い章だけ。作り直しでも章概要はそのまま使う） ---
    for n in range(lo, hi + 1):
        if _cancelled(job):
            return
        ch = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?", (work["id"], n))
        if not ch:
            cid = db.run("INSERT INTO chapters(work_id, number, title, outline, status) "
                         "VALUES(?,?,'','','outlined')", (work["id"], n))
            ch = db.one("SELECT * FROM chapters WHERE id=?", (cid,))
        if not (ch["outline"] or "").strip():
            _range_one_outline(work, ch)
    # --- 展開計画：作り直しでは作り直し、続き作成・前半では無い章だけ作る ---
    all_chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number",
                        (work["id"],))
    for n in range(lo, hi + 1):
        if _cancelled(job):
            return
        ch = db.one("SELECT * FROM chapters WHERE work_id=? AND number=?", (work["id"], n))
        if not ch:
            continue
        if redo and ch["status"] in ("outlined", "generated"):
            _expand_one_plan(work, ch, all_chapters)
        elif not redo and ch["status"] == "outlined" \
                and not latest_artifact(work["id"], ch["id"], "plan"):
            _expand_one_plan(work, ch, all_chapters)
    # --- 本文（推敲なし） ---
    if redo:
        db.run("UPDATE chapters SET status='outlined' WHERE work_id=? AND number BETWEEN ? AND ? AND status='generated'",
               (work["id"], lo, hi))
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number BETWEEN ? AND ? "
                    "AND status IN ('outlined','generated') ORDER BY number",
                    (work["id"], lo, hi))
    thread = (work.get("mode") or "switch") == "thread"
    if not _body_pass(job, work, chapters, thread=thread):
        return
    if thread:
        set_stage(work["id"], "body_ready")
        notify(f"【小説ハーネス】「{work['title']}」の範囲生成（第{lo}章〜第{hi}章）が終わりました（推敲なし）。"
               "仕上げは「4. 仕上げ修正のみ」ボタンで実行してください。")
    else:
        set_stage(work["id"], "wait_model")
        notify(f"【小説ハーネス】「{work['title']}」の範囲生成（第{lo}章〜第{hi}章）の1次出力が終わりました。"
               "2次修正に使うモデルへ切り替えてください。")


def revise_chapters(job, work, chapters, model_changed=False):
    """与えられた章を現在ロード中のモデルで改修し、final にする。

    model_changed=True（切替モードでモデルが変わった後の2次修正）のときは、
    2次用 Context Window を使って文脈量と Max Tokens を再配置する。
    モデルが変わらない場合（スレッドモード等）は通常の Context Window の配分を使う。
    """
    eff_ctx = ctx_window_revise() if model_changed else None
    for ch in chapters:
        if _cancelled(job):
            return False
        if ch["number"] < 1:
            continue  # 第0章（読み込んだ著者の原稿）は決して書き換えない
        draft = latest_artifact(work["id"], ch["id"], "draft")
        body = read_text(draft["path"]) if draft else ""
        if not body.strip():
            # 空の本文を渡すと、モデルの創作が完成稿として保存されてしまう
            add_notice(work, f"第{ch['number']}章は1次出力の本文が無いため、2次修正を飛ばしました。")
            continue
        set_chapter_status(ch["id"], "revising")
        pw = progress_writer(work, ch, "2次修正")
        try:
            revised = llm.chat(
                "auto", prompts.REVISE_SYSTEM + sys_note(work, ch),
                prompts.REVISE_USER.format(
                    settings=settings_text(work, ctx=eff_ctx, ch=ch, omit_source=True),
                    number=ch["number"], title=ch["title"], text=body),
                max_tokens=revise_max_tokens(model_changed),
                temperature=temperature(), progress=pw, body=True,
                window=eff_ctx if model_changed else ctx_window(), phase=f"第{ch['number']}章 2次修正中")
            clear_partial(work, ch)
        except llm.LoopDetectedError as e:
            save_loop_log(work, ch, "2次修正", e)
            clear_partial(work, ch)
            set_chapter_status(ch["id"], "generated")
            raise
        except llm.JobCancelledError:
            clear_partial(work, ch)
            set_chapter_status(ch["id"], "generated")
            raise
        except Exception:
            clear_partial(work, ch)
            raise
        target = work_min_chars(work)
        if target > 0 and len(revised) < target:
            msg = (f"第{ch['number']}章の2次修正後の本文が最低{target}文字を下回りました"
                   f"（修正後{len(revised)}文字／1次出力{len(body)}文字）。"
                   "校正で短くなった可能性があります。章ページで文字数を確認してください。")
            add_notice(work, msg)
            notify(f"【小説ハーネス】「{work['title']}」{msg}")
        save_artifact(work, ch, "revised", f"ch{ch['number']:03d}.txt", revised)
        save_artifact(work, ch, "final", f"ch{ch['number']:03d}.txt", revised)
        bump_body_version(ch["id"], "final")
        set_chapter_status(ch["id"], "final")
    return True


def do_generate_thread(job, work):
    """スレッドモード：モデル切替なし。章ごとに独立したコンテクスト（スレッド）で進行する。

    各章のスレッドには、アップロードしたTXT・設定資料・全章概要・前章までの要約・その章の概要だけを入れる。
    他章の本文そのものは入れない（コンテクスト長節約）。生成→要約までで止めるのが
    既定（推敲なし）。payload の finish=1 のときだけ、同モデルで仕上げ修正まで
    一章ずつ完結させる（1回で監修まで進めない方針のため通常は使わない）。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    finish = bool(payload.get("finish"))
    try:
        run_term_check(work)
    except Exception:
        pass
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 AND status IN ('outlined','generated') ORDER BY number",
                    (work["id"],))
    for ch in chapters:
        if _cancelled(job):
            return
        if ch["status"] != "generated":
            set_chapter_status(ch["id"], "generating")
            mark_body_incomplete(ch["id"])  # 状態・要約まで終わるまでは未完成
            pw = progress_writer(work, ch, "生成")
            try:
                instruction = design_prompt(work, ch, work["request"], use_tail=False) + plan_instruction(work, ch)
                used_model = llm.current_model()
                prev_state = current_state(work, ch["number"])
                body = llm.chat(
                    "auto", prompts.CHAPTER_SYSTEM + sys_note(work, ch),
                    prompts.CHAPTER_USER.format(
                        instruction=instruction, settings=settings_text(work, ch=ch),
                        state=prev_state,
                        outlines=outlines_text(work),
                        summaries=summaries_text(work, ch["number"]),
                        prev_tail="",
                        number=ch["number"], title=ch["title"], outline=ch["outline"],
                        forbidden=forbidden_scope_text(work, ch),
                        min_chars_note=min_chars_note(work)),
                    max_tokens=body_max_tokens(),
                    temperature=temperature(), progress=pw, body=True, phase=f"第{ch['number']}章 本文を生成中")
                save_think(work, ch)
                body = ensure_min_chars(job, work, ch, body, progress=pw)
                save_artifact(work, ch, "draft", f"ch{ch['number']:03d}.txt", body)
                bump_body_version(ch["id"], "draft")
                clear_partial(work, ch)
                db.set_setting(f"work:{work['id']}:draft_model", used_model)
                update_state(work, ch, body, prev_state)
                summary = llm.chat(
                    "auto", prompts.SUMMARY_SYSTEM,
                    prompts.SUMMARY_USER.format(number=ch["number"], title=ch["title"], text=body),
                    max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
                    temperature=temperature(), phase=f"第{ch['number']}章 要約を作成中")
                save_artifact(work, ch, "summary", f"ch{ch['number']:03d}.txt", summary)
                set_chapter_status(ch["id"], "generated")
            except llm.LoopDetectedError as e:
                save_loop_log(work, ch, "スレッド生成", e)
                clear_partial(work, ch)
                set_chapter_status(ch["id"], "outlined")
                raise
            except llm.JobCancelledError:
                clear_partial(work, ch)
                set_chapter_status(ch["id"], "outlined")
                raise
            except Exception:
                clear_partial(work, ch)
                raise
            ch = dict(ch, status="generated")
        if finish and not revise_chapters(job, work, [ch]):
            return
    if not finish:
        set_stage(work["id"], "body_ready")
        notify(f"【小説ハーネス】「{work['title']}」の本文生成が終わりました（推敲なし・モデル切替なし）。"
               "仕上げ（監修）は「4. 仕上げ修正のみ」ボタンで実行してください。")
        return
    set_stage(work["id"], "done")
    db.set_setting(f"work:{work['id']}:revise_model", str(llm.loaded_model() or ""))
    notify(f"【小説ハーネス】「{work['title']}」がスレッドモードで完成しました（使用モデル：{llm.loaded_model()}、モデル切替なし）。"
           "出力ページからダウンロードできます。")


def do_revise_all(job, work):
    """2次修正：モデルが切り替わったことを API で検知してから改修する。切替待ちは無期限。

    スレッドモードの作品では切替を待たず、現在のモデルのまま即時実行する。
    第0章（続き作品で読み込んだ著者の原稿）は対象にしない。
    """
    if work_mode(work) == "thread":
        set_stage(work["id"], "revising")
        chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 AND status='generated' ORDER BY number", (work["id"],))
        if not revise_chapters(job, work, chapters):
            return
        set_stage(work["id"], "done")
        db.set_setting(f"work:{work['id']}:revise_model", str(llm.loaded_model() or ""))
        notify(f"【小説ハーネス】「{work['title']}」の仕上げ修正が完了しました（モデル切替なし）。")
        return
    pid = providers.active_provider_id()
    if providers.is_external(pid) and not llm.MOCK:
        # 外部はモデル切替をサーバー側で待たない：接続先ごとの「修正用モデル」を
        # 指定して送る（#41 PR ②。空なら通常のモデルのまま）
        main_model = providers.model(pid)
        new_model = providers.revise_model(pid)
        set_stage(work["id"], "revising")
        db.set_setting(f"work:{work['id']}:revise_model", new_model)
        chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 AND status='generated' ORDER BY number", (work["id"],))
        token = llm.MODEL_OVERRIDE.set(new_model)
        try:
            ok = revise_chapters(job, work, chapters, model_changed=new_model != main_model)
        finally:
            llm.MODEL_OVERRIDE.reset(token)
        if not ok:
            return
        set_stage(work["id"], "done")
        notify(f"【小説ハーネス】「{work['title']}」の2次修正が完了しました（使用モデル：{new_model}）。"
               "出力ページからダウンロードできます。")
        return
    set_stage(work["id"], "wait_model")
    from_model = db.get_setting(f"work:{work['id']}:draft_model", "")
    hint = revise_hint()
    notify(f"【小説ハーネス】「{work['title']}」2次修正の待機中です。"
           f"現在のモデル（{llm.loaded_model() or from_model or '不明'}）から、修正用モデルに切り替えてください。")

    def on_wait(elapsed):
        notify(f"【小説ハーネス】「{work['title']}」はモデル切替待ちです（{int(elapsed // 3600)}時間経過）。")

    if from_model:
        new_model = llm.wait_for_model_change(
            from_model, hint=hint or None,
            should_stop=lambda: _cancelled(job), on_wait=on_wait)
        if not new_model:
            return
    elif hint:
        if not llm.wait_for_model(hint, should_stop=lambda: _cancelled(job), on_wait=on_wait):
            return
        new_model = llm.loaded_model()
    else:
        new_model = llm.loaded_model()

    set_stage(work["id"], "revising")
    db.set_setting(f"work:{work['id']}:revise_model", str(new_model or ""))
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? AND number>=1 AND status='generated' ORDER BY number", (work["id"],))
    if not revise_chapters(job, work, chapters, model_changed=True):
        return
    set_stage(work["id"], "done")
    notify(f"【小説ハーネス】「{work['title']}」の2次修正が完了しました（使用モデル：{new_model}）。"
           "出力ページからダウンロードできます。")


def glossary_get(term):
    row = db.one("SELECT * FROM glossary WHERE term=?", (term,))
    return row["memo"] if row else None


def glossary_put(term, memo):
    db.run("INSERT INTO glossary(term, memo, created_at, updated_at) VALUES(?,?,?,?) "
           "ON CONFLICT(term) DO UPDATE SET memo=excluded.memo, updated_at=excluded.updated_at",
           (term, memo, db.now(), db.now()))


def glossary_filename(term) -> str:
    """用語メモのファイル名（#27）。読みやすさのため先頭40文字を残し、
    用語全体のハッシュ8桁を付けて、記号違い・41文字目以降違いの用語と衝突させない。"""
    head = re.sub(r"[^\w]+", "_", term)[:40]
    digest = hashlib.sha1(term.encode("utf-8")).hexdigest()[:8]
    return f"glossary_{head}_{digest}.txt"


def character_filename(name, origin="") -> str:
    """キャラクター資料のファイル名（#83）。同じ名前でも原作が違えば衝突させない。

    用語メモ（#27）と同じく、読みやすい先頭文字と名前＋原作のハッシュを付ける。
    """
    origin = origin or ""
    head = re.sub(r"[^\w]+", "_", name)[:40]
    origin_head = re.sub(r"[^\w]+", "_", origin)[:20]
    digest = hashlib.sha1(f"{name}\0{origin}".encode("utf-8")).hexdigest()[:8]
    if origin_head:
        return f"character_{head}_{origin_head}_{digest}.txt"
    return f"character_{head}_{digest}.txt"


def _legacy_glossary_filename(term) -> str:
    """v2.0 までの用語メモのファイル名（先頭40文字のみ。衝突し得る）。"""
    return "glossary_" + re.sub(r"[^\w]+", "_", term)[:40] + ".txt"


def glossary_artifacts_for(term, rows):
    """rows（kind='glossary' の成果物行）のうち、term の用語メモだけを返す（#27）。

    新しい名前はファイル名の完全一致で判定する。旧名（衝突し得る）は、
    ファイル先頭行が「【用語】{term}」（search.lookup_word の書式）の
    ものだけを本人と認め、別用語のメモを巻き込まない。
    """
    new, legacy = glossary_filename(term), _legacy_glossary_filename(term)
    out = []
    for a in rows:
        name = os.path.basename(a["path"] or "")
        if name == new:
            out.append(a)
        elif name == legacy:
            first = read_text(a["path"], limit=500).split("\n", 1)[0].strip()
            if first == f"【用語】{term}":
                out.append(a)
    return out


def resolve_term(work, term):
    """用語DBにあれば再検索せずそれを使い、なければWeb検索して用語DBに覚える。

    戻り値は (memo, 新規追加かどうか)。用語DBはワークスペースを消しても残る。
    """
    memo = glossary_get(term)
    if memo:
        return memo, False
    memo = search.lookup_word(term)
    glossary_put(term, memo)
    return memo, True


def add_notice(work, body):
    # 外部の接続先を使っている間は接続先名を添える（#41 PR ②。ローカルは従来の文面）
    body = body + providers.notice_suffix()
    # 直前と同文のお知らせは重ねて出さない（停止を繰り返した際の同文連投対策）
    last = db.one("SELECT body FROM notices WHERE work_id=? ORDER BY id DESC LIMIT 1",
                  (work["id"],))
    if last and last["body"] == body:
        return
    db.run("INSERT INTO notices(work_id, body, created_at) VALUES(?,?,?)",
           (work["id"], body, db.now()))


# お知らせ用の工程名は jobs_meta が正本（#8。range_generate の文言は
# 画面側「範囲指定の生成（概要＋本文）」に統一した）
from jobs_meta import NOTICE_JOB_LABELS


def _retry_notice_text(attempt, total, wait_s, chars, phase):
    """通信断リトライのお知らせ文（#6、llm.RETRY_NOTICE から呼ばれる）。"""
    label = phase or "生成"
    return (f"{label}：推論サーバーとの接続が切れたため再試行します"
            f"（{attempt}/{total}、切断までに約{chars}文字受信、{wait_s}秒後に再試行）")


def _truncation_notice_text(phase, chars, reason="length"):
    """本文系の出力が途中まで切れたときのお知らせ文（#41 仕様34・#59）。"""
    label = phase or "生成"
    if reason == "sensitive":
        return (f"{label}：接続先がセンシティブな内容を検出して生成を打ち切ったため、本文が約{chars}文字の"
                "途中で切れています。表現を和らげてから「続き」で書き足してください")
    return (f"{label}：出力上限（Max Tokens）に達したため、本文が約{chars}文字の途中で"
            "切れています。必要なら「続き」で書き足してください")


def _congestion_notice_text(attempt, total, wait_s, err, phase):
    """混雑リトライのお知らせ文（#41 統合仕様10）。"""
    label = phase or "生成"
    why = ("最初の応答が届かなかった" if getattr(err, "code", None) == "first_token_timeout"
           else "接続先が混雑している")
    return f"{label}：{why}ため再試行します（{attempt}/{total}、{wait_s}秒後）"


def _on_fallback(work, job_id, event, frm, to, detail, phase):
    """フォールバックの記録：お知らせとポップアップ（統合仕様10・11・13、変更E）。

    同じジョブのポップアップは group で最新1件に集約する。
    """
    pid = providers.active_provider_id()
    to_label = providers.model_label(pid, to)
    from_label = providers.model_label(pid, frm)
    if event == "switched":
        title = "フォールバックしました"
        body = f"{detail}、{to_label} にフォールバックしました（{from_label} から。このジョブの間は {to_label} を使います）"
    else:
        title = "フォールバックできませんでした"
        body = f"{from_label} が混雑していたため {to_label} へのフォールバックを試みましたが、失敗しました：{detail}"
    if phase:
        body += f"【発生箇所：{phase}】"
    if work:
        body_with_title = f"「{work['title']}」：{body}"
        add_notice(work, body)
    else:
        body_with_title = body
    popups.push("fallback", title, body_with_title, group=f"fallback:{job_id}")


def _queue_left(work_id):
    """その作品で実行待ち（queued）のジョブ数。"""
    rows = db.q("SELECT COUNT(*) AS n FROM jobs WHERE work_id=? AND status='queued'",
                (work_id,))
    return rows[0]["n"] if rows else 0


def checked_terms(work):
    try:
        return json.loads(db.get_setting(f"work:{work['id']}:checked_terms", "[]"))
    except ValueError:
        return []


# 用語検索が通信エラーのまま続くときの打ち切り回数（#82）
TERM_FAIL_MAX = 3


def term_fail_counts(work):
    try:
        data = json.loads(db.get_setting(f"work:{work['id']}:term_fail_counts", "{}"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _term_not_found(exc):
    """検索はできたがヒットが無かった（従来どおり確認済みにして再検索しない）。"""
    return isinstance(exc, search.LookupNotFound)


# 用語チェックで受け付ける「種類」（#52 B）。これ以外の種類・書式の崩れた行は捨てる
TERM_KINDS = {"スラング", "略語", "実在の固有名詞", "専門用語"}
_HIRAGANA_ONLY = re.compile(r"[\u3041-\u309fー]+")
_HAS_LETTER = re.compile(r"[A-Za-zＡ-Ｚａ-ｚ\u3041-\u30ff\u4e00-\u9fff]")


def term_check_max():
    """1回の用語チェックで調べる語の上限（#52 D。設定 term_check_max、既定5、1〜20）。"""
    try:
        return max(1, min(20, int(db.get_setting("term_check_max", "") or 5)))
    except ValueError:
        return 5


def parse_term_lines(out, known=()):
    """用語チェックの出力（「語｜種類」）から、調べる語を取り出す（#52 B・D）。

    - 種類が TERM_KINDS 以外、または「｜」の無い行は捨てる
    - 1文字の語、文字を含まない語（数字・記号だけ）は捨てる
    - ひらがなだけの語は一般語のことが多いので捨てる。ただし種類が「スラング」「略語」なら残す
      （「てぇてぇ」「ぴえん」などのネットスラングはひらがなだけで書かれるため）
    - 既知の語・重複は除く
    """
    known = set(known)
    terms = []
    for line in (out or "").splitlines():
        line = re.sub(r"^[・\-*\s　]+", "", line).strip()
        if not line or line == "なし":
            continue
        m = re.split(r"[｜|]", line, maxsplit=1)
        if len(m) != 2:
            continue
        t = m[0].strip().strip("「」『』")
        kind = m[1].strip().strip("「」『』（）()")
        if kind not in TERM_KINDS:
            continue
        if not (2 <= len(t) <= 50) or not _HAS_LETTER.search(t):
            continue
        if _HIRAGANA_ONLY.fullmatch(t) and kind not in ("スラング", "略語"):
            continue
        if t in known or t in terms:
            continue
        terms.append(t)
    return terms


def term_check_text(work):
    """用語チェックの対象：利用者が入れた文章（設定・依頼・読み込んだ資料）だけ（#52 A）。

    分析・章の概要・本文の下書きはモデル自身が書いたものなので含めない
    （自分で書いた言葉を「知らない」として検索するのを防ぐ）。
    """
    texts = [work["settings"] or "", work["request"] or ""]
    for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='source' ORDER BY id", (work["id"],)):
        texts.append(read_text(a["path"]))
    return "\n\n".join(t for t in texts if t)[:ctx_budget_chars()]


def run_term_check(work, force=False):
    """モデルに調べる必要のある語を指摘させ、用語DB→Web検索の順で解決する。

    #52：対象は利用者が入れた文章だけ（A）。指示を絞り「語｜種類」で選り分ける（B）。
    工程の開始時の自動実行（force=False）は、対象の文章が前回から変わっていなければ
    飛ばす（C）。手動の「用語チェック」（force=True）は必ず実行する。上限は設定（D）。
    検索が成功した語（見つからなかった語を含む）だけ確認済みにし、通信エラーの語は
    次回また調べる。失敗が TERM_FAIL_MAX 回続いた語は確認済み扱いにする（#82）。
    """
    if not web_search_on(work):
        return
    blob = term_check_text(work)
    if not blob.strip():
        return
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    hkey = f"work:{work['id']}:term_check_hash"
    if not force and db.get_setting(hkey, "") == digest:
        return
    known = [r["term"] for r in db.q("SELECT term FROM glossary ORDER BY term")]
    checked = checked_terms(work)
    known_all = sorted(set(known) | set(checked))
    out = llm.chat(
        "auto", prompts.TERM_EXTRACT_SYSTEM,
        prompts.TERM_EXTRACT_USER.format(known="\n".join(known_all) or "（なし）", text=blob),
        max_tokens=1024, temperature=0.2, phase="用語をチェック中")
    terms = parse_term_lines(out, known_all)[:term_check_max()]
    if not terms:
        db.set_setting(hkey, digest)
        return
    added, cached = [], []
    existing = db.q("SELECT * FROM artifacts WHERE work_id=? AND kind='glossary'", (work["id"],))
    fail_counts = term_fail_counts(work)
    pending_fail = False
    for t in terms:
        try:
            memo, is_new = resolve_term(work, t)
        except Exception as e:
            # 「見つからなかった」は検索できた結果なので、従来どおり確認済みにする（#82）
            if _term_not_found(e):
                checked.append(t)
                fail_counts.pop(t, None)
                continue
            # 通信エラー以外（用語DBへの書き込み失敗など）もここに来る。原因調査用に残す
            print(f"[novel-harness] 用語検索に失敗: {t}: {e}", flush=True)
            n = int(fail_counts.get(t, 0) or 0) + 1
            fail_counts[t] = n
            if n >= TERM_FAIL_MAX:
                checked.append(t)
            else:
                pending_fail = True
            continue
        fail_counts.pop(t, None)
        checked.append(t)
        # 既にこの用語のメモがあれば作らない（別用語の似た名前と取り違えない・#27）
        if not glossary_artifacts_for(t, existing):
            save_artifact(work, None, "glossary", glossary_filename(t), memo)
        (added if is_new else cached).append(t)
    db.set_setting(f"work:{work['id']}:checked_terms", json.dumps(checked, ensure_ascii=False))
    db.set_setting(f"work:{work['id']}:term_fail_counts", json.dumps(fail_counts, ensure_ascii=False))
    # 通信エラーで未確認の語が残っている間はハッシュを保存せず、自動の再実行でも調べ直す（#82）。
    # その間は用語抽出の llm.chat も再実行される。失敗上限で収束するが、外部接続先では呼び出しが増える
    if not pending_fail:
        db.set_setting(hkey, digest)
    if added:
        body = "知らない言葉があったので検索し、用語DBに追加しました：" + "、".join(added)
        add_notice(work, body)
        notify(f"【小説ハーネス】「{work['title']}」{body}")
    if cached:
        add_notice(work, "用語DBに既存のメモがあり、再検索せず使用しました：" + "、".join(cached))


def do_term_check(job, work):
    run_term_check(work, force=True)  # 手動の用語チェックは、文章が変わっていなくても必ず実行（#52 C）


def do_search_term(job, work):
    """Web検索：用語の意味、またはキャラクター概要を調べて資料化する。

    外部へ送るのは検索語（単語・キャラ名）だけ。原稿本文は送らない。
    """
    if not web_search_on(work):
        raise RuntimeError("Web検索がOFFになっています（全体設定、またはこのワークスペースのトグル）。")
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    mode = payload.get("mode", "word")
    term = (payload.get("term") or "").strip()
    if not term:
        raise RuntimeError("検索語が空です。")
    if mode == "character":
        if not is_fanfic(work):
            raise RuntimeError("キャラクター検索は二次創作ONのワークスペースで使えます。")
        origin = (payload.get("origin") or "").strip()
        material = search.gather_character_material(term, origin)
        profile = llm.chat(
            "auto", prompts.CHARACTER_PROFILE_SYSTEM.replace("{name}", term) + sys_note(work),
            prompts.CHARACTER_PROFILE_USER.format(
                label=f"{origin} {term}".strip(), material=material),
            max_tokens=max_tokens("max_tokens_design", "MAX_TOKENS_DESIGN", 8192),
            temperature=temperature(), phase="用語の意味を検索中")
        fname = character_filename(term, origin)
        _move_reserved_sources(work)  # 起動時の改名に失敗していても、素材に上書きしない（#78）
        save_artifact(work, None, "character", fname, profile)
        notify(f"【小説ハーネス】「{work['title']}」のキャラクター概要（{term}）を作成しました。")
    else:
        memo, is_new = resolve_term(work, term)
        save_artifact(work, None, "glossary", glossary_filename(term), memo)
        if is_new:
            add_notice(work, f"知らない言葉があったので検索し、用語DBに追加しました：{term}")
        notify(f"【小説ハーネス】「{work['title']}」の用語メモ（{term}）を作成しました。")


def _restore_status(work, ch, prev_status):
    """再生成が中断した章の状態を戻す。書き足しの途中保存で下書きが欠けていたり、
    final を消した後だったりするので、元が本文ありの状態なら成果物から決め直す。"""
    if prev_status in ("generated", "final"):
        reset_stuck_chapters(work["id"])
    else:
        set_chapter_status(ch["id"], prev_status)


def do_regen_chapter(job, work):
    """章ページの「修正要綱」からの再生成：要綱を生成指示に含めて、その章だけを作り直す。

    入力状態（前章の終了状態／初期状態）は変えずに本文を作り直し、終了状態と要約も
    新しい本文に合わせて更新する。2次修正済みだった場合は revised/final が古くなるので消す。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("再生成する章が見つかりません。")
    if ch["number"] < 1:
        raise RuntimeError("第0章（読み込んだ文書）は再生成できません。")
    notes = (payload.get("notes") or "").strip()
    prev_status = ch["status"]
    set_chapter_status(ch["id"], "generating")
    rev_outline = ""
    if payload.get("use_rev_outline"):
        rev_art = latest_artifact(work["id"], ch["id"], "rev_outline")
        if rev_art:
            rev_outline = read_text(rev_art["path"]).strip()
    if rev_outline:
        # 修正概要フロー：生成指示書も修正概要に合わせて作り直し（別スレッド実行）、
        # 本文は修正概要に従って生成する。正規の章概要（chapters.outline）は変えない。
        intent = (work["request"] or "")
        if notes:
            intent = (intent + f"\n\n【修正要綱】\n{notes}").strip()
        base_instruction = design_prompt(work, ch, intent)
        instruction = (base_instruction + plan_instruction(work, ch)
                       + "\n\n【重要】この章は下記の「修正概要」に従って書いてください。"
                         "全章概要にある同章の記述より修正概要を優先します。"
                       + f"\n\n【修正概要】\n{rev_outline}")
        if notes:
            instruction = (instruction + f"\n\n【修正要綱】\n{notes}").strip()
    else:
        design = latest_artifact(work["id"], ch["id"], "prompt")
        base_instruction = read_text(design["path"]) if design else ""
        instruction = base_instruction + plan_instruction(work, ch)
        if notes:
            instruction = (instruction + f"\n\n【修正要綱】\n{notes}").strip()
    prev_state = current_state(work, ch["number"])
    pw = progress_writer(work, ch, "再生成")
    try:
        body = llm.chat(
            "auto", prompts.CHAPTER_SYSTEM + sys_note(work, ch),
            prompts.CHAPTER_USER.format(
                instruction=instruction, settings=settings_text(work, ch=ch),
                state=prev_state,
                outlines=outlines_text(work),
                summaries=summaries_text(work, ch["number"]),
                prev_tail=prev_tail(work, ch["number"]) if work_mode(work) != "thread" else "",
                number=ch["number"], title=ch["title"],
                outline=rev_outline or ch["outline"],
                forbidden=forbidden_scope_text(work, ch),
                min_chars_note=min_chars_note(work)),
            max_tokens=body_max_tokens(),
            temperature=temperature(), progress=pw, body=True, phase=f"第{ch['number']}章 本文を生成中")
        save_think(work, ch)
        body = ensure_min_chars(job, work, ch, body, progress=pw)
        save_artifact(work, ch, "draft", f"ch{ch['number']:03d}.txt", body)
        bump_body_version(ch["id"], "draft")
        mark_body_incomplete(ch["id"], False)
        clear_partial(work, ch)
        for kind in ("revised", "final"):
            for a in db.q("SELECT * FROM artifacts WHERE work_id=? AND chapter_id=? AND kind=?",
                          (work["id"], ch["id"], kind)):
                try:
                    old = read_text(a["path"])
                    if old:
                        _save_backup(work, ch, kind, old)
                except OSError:
                    pass
                remove_work_file(a["path"])
                db.run("DELETE FROM artifacts WHERE id=?", (a["id"],))
        if payload.get("with_state", True):
            update_state(work, ch, body, prev_state)
            summary = llm.chat(
                "auto", prompts.SUMMARY_SYSTEM,
                prompts.SUMMARY_USER.format(number=ch["number"], title=ch["title"], text=body),
                max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
                temperature=temperature(), phase=f"第{ch['number']}章 要約を作成中")
            save_artifact(work, ch, "summary", f"ch{ch['number']:03d}.txt", summary)
    except llm.LoopDetectedError as e:
        save_loop_log(work, ch, "章の再生成", e)
        clear_partial(work, ch)
        _restore_status(work, ch, prev_status)
        raise
    except llm.JobCancelledError:
        clear_partial(work, ch)
        _restore_status(work, ch, prev_status)
        raise
    except Exception:
        clear_partial(work, ch)
        raise
    set_chapter_status(ch["id"], "generated")
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章を修正要綱つきで再生成しました。")


def do_revise_outline(job, work):
    """修正要綱フロー第1段：修正要綱に沿って、その章の「修正概要」を作り直す。

    正規の章概要（chapters.outline）は上書きせず、成果物 kind='rev_outline' に
    保存する。章ページで内容を確認・編集し、OKなら第2段（本文の再生成）へ進む。
    使った修正要綱は設定 rev_outline_notes:<章ID> に残し、画面に併記する。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("修正概要を作る章が見つかりません。")
    notes = (payload.get("notes") or "").strip()
    if not notes:
        raise RuntimeError("修正要綱が空です。直したい点を入力してください。")
    text = _make_rev_outline(work, ch, ch["outline"], notes,
                             f"第{ch['number']}章 修正概要を作成中")
    save_artifact(work, ch, "rev_outline", f"ch{ch['number']:03d}_rev_outline.txt", text)
    db.set_setting(f"rev_outline_notes:{ch['id']}", notes)
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章の修正概要ができました。"
           "章ページで確認し、よければ本文を再生成してください。")


def _rebuild_start_state(work, ch, prev_state, base_outline):
    """軽量モード用：前章終了時の状態と土台の概要から、この章の開始状態を作り直す。

    結果は修正概要づくりの材料に使うだけで、展開計画や状態チェーンへは保存しない。
    生成結果が空なら前章終了時の状態をそのまま使う。
    """
    try:
        text = llm.chat(
            "auto", prompts.REV_START_STATE_SYSTEM,
            prompts.REV_START_STATE_USER.format(
                prev_state=prev_state or "（なし）",
                number=ch["number"], title=ch["title"], outline=base_outline),
            max_tokens=max_tokens("max_tokens_summary", "MAX_TOKENS_SUMMARY", 4096),
            temperature=temperature(), phase=f"第{ch['number']}章 開始状態を作り直し中")
    except llm.LoopDetectedError as e:
        save_loop_log(work, ch, "開始状態の作り直し", e)
        raise
    return text.strip() or prev_state


def _rev_outline_user_slim(work, ch, base_outline, notes):
    """軽量モードのユーザープロンプト：全章概要と展開計画の全文を使わず、
    前章終了時の状態と章開始時の状態（作り直し）で前後のつながりを担保する。

    第1章（前章がない）では作り直しをせず、初期状態／current_state の結果を
    そのまま開始状態として使う。
    """
    prev_state = current_state(work, ch["number"])
    if ch["number"] > 1:
        start_state = _rebuild_start_state(work, ch, prev_state, base_outline)
    else:
        start_state = prev_state
    return prompts.REV_OUTLINE_USER_SLIM.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        prev_state=prev_state or "（なし）", start_state=start_state or "（なし）",
        number=ch["number"], title=ch["title"], outline=base_outline, notes=notes)


def _make_rev_outline(work, ch, base_outline, notes, phase, slim=False):
    """修正概要の本文を生成して返す（保存は呼び出し側）。

    base_outline は作り直しの土台：通常は正規の章概要、追記ラウンドでは
    前回の修正概要を渡す。slim=True（追記のみの軽量モード）では全章概要と
    展開計画の全文を入れず、前後の状態だけで作る（_rev_outline_user_slim）。
    """
    if slim:
        user = _rev_outline_user_slim(work, ch, base_outline, notes)
    else:
        user = _rev_outline_user(work, ch, base_outline, notes)
    try:
        text = llm.chat(
            "auto", prompts.REV_OUTLINE_SYSTEM + sys_note(work, ch), user,
            max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
            temperature=temperature(), phase=phase)
    except llm.LoopDetectedError as e:
        save_loop_log(work, ch, "修正概要の作成", e)
        raise
    if not text.strip():
        raise RuntimeError("修正概要の生成結果が空でした。もう一度お試しください。")
    return text


def _rev_outline_user(work, ch, base_outline, notes):
    """従来のユーザープロンプト：全章概要と展開計画の全文を材料に入れる。"""
    plan_secs = get_plan(work, ch)
    plan_text = plan_to_text(plan_secs) if plan_secs else "（なし）"
    return prompts.REV_OUTLINE_USER.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        outlines=outlines_text(work),
        state=current_state(work, ch["number"]),
        number=ch["number"], title=ch["title"], outline=base_outline,
        plan=plan_text, notes=notes)


def _revise_target(job, work):
    """追記系ジョブの対象章と追記文を取り出す（検証込み）。"""
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("修正概要へ追記する章が見つかりません。")
    notes = (payload.get("notes") or "").strip()
    if not notes:
        raise RuntimeError("追記の修正指示が空です。追加で直したい点を入力してください。")
    return ch, notes


def _append_rev_outline(work, ch, notes, slim=False):
    """今の修正概要へ追記を反映した新しい修正概要を保存し、累積要綱を返す。

    追記は単発で渡さず、前回までの修正指示へ「【1回目】【2回目】…」と
    回数マーカー付きで積み増した累積要綱をまとめ、修正概要の作り直しには
    その累積要綱ごと入れ込む（過去の回の指示が作り直しで薄れないように）。
    累積要綱は rev_outline_notes に保存され、章ページの「使った修正要綱」
    に各回の追記内容が残る。旧形式の【追記N】マーカーも回数に数える。
    """
    prev_art = latest_artifact(work["id"], ch["id"], "rev_outline")
    prev_text = read_text(prev_art["path"]).strip() if prev_art else ""
    if not prev_text:
        raise RuntimeError("追記する修正概要がまだありません。"
                           "先にステップ1で修正概要を作成してください。")
    old_notes = db.get_setting(f"rev_outline_notes:{ch['id']}", "")
    n = len(re.findall(r"【追記\d+】|【\d+回目】", old_notes)) + 1
    if old_notes:
        cumulative = (old_notes + f"\n【{n}回目】\n{notes}").strip()
    else:
        cumulative = f"【{n}回目】\n{notes}"
    text = _make_rev_outline(work, ch, prev_text, cumulative,
                             f"第{ch['number']}章 修正概要へ追記中", slim=slim)
    save_artifact(work, ch, "rev_outline", f"ch{ch['number']:03d}_rev_outline.txt", text)
    db.set_setting(f"rev_outline_notes:{ch['id']}", cumulative)
    return cumulative


def do_revise_append(job, work):
    """修正概要への追記のみ（本文は再生成しない）。

    新しい修正概要を確認してから、ステップ2で本文を再生成する使い方。
    payload の slim が真なら軽量モード（全章概要・展開計画の全文を使わず、
    前後の状態だけで作り直す）。
    """
    ch, notes = _revise_target(job, work)
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    _append_rev_outline(work, ch, notes, slim=bool(payload.get("slim")))
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章の修正概要へ追記しました。"
           "章ページで確認し、よければ本文を再生成してください。")


def do_revise_more(job, work):
    """修正概要への追記＋本文の再生成（2回目以降の修正ラウンド）。

    今の修正概要を土台に、追記の修正指示を反映した新しい修正概要を作り、
    続けてその修正概要で本文を再生成する（do_regen_chapter の修正概要
    経路を共用）。正規の章概要は変えない。
    """
    ch, notes = _revise_target(job, work)
    cumulative = _append_rev_outline(work, ch, notes)
    sub_job = dict(job)
    sub_job["payload"] = json.dumps(
        {"chapter_id": ch["id"], "notes": cumulative, "use_rev_outline": True})
    do_regen_chapter(sub_job, work)


def do_regen_full(job, work):
    """「展開計画〜終了状態まで自動再生成」：この章の展開計画を作り直し、
    続けて本文＋終了状態・要約を再生成する（本文側は do_regen_chapter 本体を共用）。

    v1.62 で「終了状態のみ（再）生成」を廃止し（ユーザー指示）、計画から
    やり直す一括導線として追加した。計画は前章までの状態から作り直されるため、
    本文も新しい計画に沿って生成される。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("再生成する章が見つかりません。")
    if ch["number"] < 1:
        raise RuntimeError("第0章（読み込んだ文書）は再生成できません。")
    chapters = db.q("SELECT * FROM chapters WHERE work_id=? ORDER BY number", (work["id"],))
    _expand_one_plan(work, ch, chapters)
    do_regen_chapter(job, work)


def do_outline_chapter(job, work):
    """章ごとの概要再生成：指定した1章の概要だけを作り直して chapters を更新する。

    全体生成の概要が途中で切れて1章だけ壊れた場合などの救済用。前後の章との
    つながりは現状の全章概要を渡して合わせる。パースできない場合は生出力を
    章のログ成果物に残してエラーにする（全体概要生成と同じ方針）。
    """
    try:
        payload = json.loads(job.get("payload") or "{}")
    except ValueError:
        payload = {}
    ch = db.one("SELECT * FROM chapters WHERE id=? AND work_id=?",
                (payload.get("chapter_id"), work["id"]))
    if not ch:
        raise RuntimeError("概要を再生成する章が見つかりません。")
    user = prompts.OUTLINE_ONE_USER.format(
        request=work["request"], settings=settings_text(work, ch=ch),
        outlines=outlines_text(work), number=ch["number"])
    if is_continuation(work):
        user += ("\n\n【重要】設定資料に含まれる既存文書は「第0章」として既に書かれた前文です。"
                 "この章の概要は、その続きとして新しい出来事を進める内容にしてください。"
                 "既存文書の内容を要約・再構成しないでください。")
    text = llm.chat(
        "auto", prompts.OUTLINE_SYSTEM + sys_note(work, ch), user,
        max_tokens=max_tokens("max_tokens_outline", "MAX_TOKENS_OUTLINE", 16384),
        temperature=temperature(), phase=f"第{ch['number']}章 概要を作成中")
    found = parse_outline_text(text)
    picked = None
    for num, title, body in found:
        if int(num) == int(ch["number"]):
            picked = (title, body)
            break
    if picked is None and found:
        picked = (found[0][1], found[0][2])
    if picked is None:
        save_artifact(work, ch, "log", f"ch{ch['number']:03d}_outline_failed.txt", text)
        raise RuntimeError("概要のパースに失敗しました（モデルの生出力を章の成果物ログに保存しました）")
    db.run("UPDATE chapters SET title=?, outline=? WHERE id=?",
           (picked[0].strip(), picked[1].strip(), ch["id"]))
    notify(f"【小説ハーネス】「{work['title']}」第{ch['number']}章の概要を再生成しました。")


HANDLERS = {"analyze": do_analyze, "outline": do_outline,
            "generate_chapters": do_generate_chapters, "revise_all": do_revise_all,
            "search_term": do_search_term, "term_check": do_term_check,
            "generate_thread": do_generate_thread, "regen_chapter": do_regen_chapter,
            "regen_full": do_regen_full,
            "expand_plans": do_expand_plans, "regen_plan": do_regen_plan,
            "expand_plan_one": do_expand_plan_one, "plan_design": do_plan_design,
            "final_check": do_final_check,
            "range_generate": do_range_generate,
            "revise_outline": do_revise_outline, "revise_more": do_revise_more,
            "revise_append": do_revise_append,
            "outline_chapter": do_outline_chapter}


def _cancelled(job):
    row = db.one("SELECT status FROM jobs WHERE id=?", (job["id"],))
    return not row or row["status"] == "cancelled"


def _write_phase(wid, label, state):
    """現在の処理フェーズを live 設定へ書く（画面表示用、llm.PHASE_SINK）。"""
    db.set_live(f"live:phase:{wid}", label)
    db.set_live(f"live:phase_state:{wid}", state)
    db.set_live(f"live:phase_at:{wid}", str(int(time.time())))


llm.PHASE_SINK = _write_phase


def _usage_sink_for(job_id):
    """そのジョブ中の LLM 呼び出しの usage を jobs.usage に累計するコールバック。"""
    def sink(rec):
        row = db.one("SELECT usage FROM jobs WHERE id=?", (job_id,))
        try:
            acc = json.loads(row["usage"] or "{}") if row else {}
        except ValueError:
            acc = {}
        acc["calls"] = acc.get("calls", 0) + 1
        for k in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
            v = rec.get(k)
            if isinstance(v, int):
                acc[k] = acc.get(k, 0) + v if isinstance(acc.get(k), int) else v
                acc["last_" + k] = v
        v = rec.get("completion_tokens")
        if isinstance(v, int):
            acc["peak_completion_tokens"] = max(acc.get("peak_completion_tokens", 0), v)
        acc["last_max_tokens"] = rec.get("max_tokens")
        if rec.get("model"):
            acc["model"] = rec["model"]
        db.run("UPDATE jobs SET usage=? WHERE id=?",
               (json.dumps(acc, ensure_ascii=False), job_id))
        # サイドバー表示用：直近の呼び出しのコンテキスト量と処理速度を全体にも残す
        try:
            if isinstance(rec.get("prompt_tokens"), int):
                db.set_live("live:prompt_tokens", str(rec["prompt_tokens"]))
            if isinstance(rec.get("completion_tokens"), int):
                db.set_live("live:completion_tokens", str(rec["completion_tokens"]))
            if isinstance(rec.get("prefill_tps"), (int, float)):
                db.set_live("live:prefill_tps", f"{rec['prefill_tps']:.1f}")
            if isinstance(rec.get("decode_tps"), (int, float)):
                db.set_live("live:decode_tps", f"{rec['decode_tps']:.1f}")
            if rec.get("model"):
                db.set_live("live:model", str(rec["model"]))
            db.set_live("live:call_at", str(time.time()))
        except Exception:
            pass
    return sink


# セット中はワーカーが新規ジョブを拾わない（DB 復元の競合防止用、Issue #5）。
WORKER_PAUSED = threading.Event()

# ワーカーのスレッド実体（/health の生死確認用、Issue #13）。
WORKER_THREAD = None


def worker_alive():
    """生成ワーカーのスレッドが生きているか。未起動（新版 DB 検知時など）は False。"""
    return WORKER_THREAD is not None and WORKER_THREAD.is_alive()


def claim_job(job_id) -> bool:
    """queued のジョブを running にする。取り出しから更新までの間に停止された
    （queued でなくなった）ジョブは実行しない（#22）。"""
    return db.run_count("UPDATE jobs SET status='running', updated_at=? "
                        "WHERE id=? AND status='queued'", (db.now(), job_id)) > 0


def finish_job(job_id, status, error=None) -> bool:
    """running のジョブだけを終了状態（done / failed / cancelled）にする（#22）。

    停止（cancelled）済みのジョブを done / failed で上書きしないよう、
    状態条件つきの1文で更新する。更新できたら True。
    """
    if error is None:
        return db.run_count("UPDATE jobs SET status=?, updated_at=? "
                            "WHERE id=? AND status='running'", (status, db.now(), job_id)) > 0
    return db.run_count("UPDATE jobs SET status=?, error=?, updated_at=? "
                        "WHERE id=? AND status='running'",
                        (status, error, db.now(), job_id)) > 0


def worker_loop():
    while True:
        if WORKER_PAUSED.is_set():
            time.sleep(0.5)
            continue
        try:
            job = db.one("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1")
            if not job:
                time.sleep(2)
                continue
            if not claim_job(job["id"]):
                continue  # 取り出した直後に停止された（#22）
            work = db.one("SELECT * FROM works WHERE id=?", (job["work_id"],))
            # ジョブ単位の状態の初期化（#41 統合仕様27・#50）：接続先とモデルを固定し、
            # フォールバックを戻す（前のジョブのフォールバックを持ち越さない）
            providers.pin_for_job()
            llm.begin_job()
            llm.set_call_log_job(job["work_id"], job["id"])
            llm.USAGE_SINK.set(_usage_sink_for(job["id"]))
            llm.CANCEL_CHECK.set((lambda jid: lambda: _cancelled({"id": jid}))(job["id"]))
            if work:
                llm.RETRY_NOTICE.set((lambda w: lambda attempt, total, wait_s, chars, phase:
                                      add_notice(w, _retry_notice_text(
                                          attempt, total, wait_s, chars, phase)))(work))
                llm.TRUNCATION_NOTICE.set((lambda w: lambda phase, chars, reason="length":
                                           add_notice(w, _truncation_notice_text(phase, chars, reason)))(work))
                llm.CONGESTION_NOTICE.set((lambda w: lambda attempt, total, wait_s, err, phase:
                                           add_notice(w, _congestion_notice_text(
                                               attempt, total, wait_s, err, phase)))(work))
            llm.FALLBACK_NOTICE.set((lambda w, jid: lambda event, frm, to, detail, phase:
                                     _on_fallback(w, jid, event, frm, to, detail, phase))(work, job["id"]))
            llm._PHASE_WID.set(job["work_id"])
            label = NOTICE_JOB_LABELS.get(job["kind"], job["kind"])
            if job["kind"] == "search_term":
                # 用語検索とキャラクター検索で同じ種別を使う（#123 の履歴表示と同じ分け方）
                try:
                    _mode = json.loads(job.get("payload") or "{}").get("mode")
                except (ValueError, AttributeError):
                    _mode = None
                label = "キャラクター検索" if _mode == "character" else "用語検索"
            if work:
                add_notice(work, f"「{label}」を開始しました。生成中です"
                                 f"（キューの残り：{_queue_left(work['id'])}件）")
            try:
                HANDLERS[job["kind"]](job, work)
                if finish_job(job["id"], "done"):
                    if work:
                        add_notice(work, f"「{label}」が終了しました"
                                         f"（キューの残り：{_queue_left(work['id'])}件）")
            except llm.JobCancelledError:
                # ユーザーの停止：生成中の接続は llm 側で切断済み。failed にはしない。
                finish_job(job["id"], "cancelled")
                if work:
                    _reset_after_job(work)
                    set_stage(work["id"], "cancelled")
                    add_notice(work, "工程が停止ボタンで中断されました。途中まで生成された章は再実行できます。")
            except Exception as e:
                traceback.print_exc()
                err = str(e)
                if isinstance(e, llm.BillingLimitError):
                    # 課金の上限：再試行せずにジョブを止め、全画面で知らせる（#41 ④・統合仕様16）
                    try:
                        popups.push("billing", "課金の上限に達しました",
                                    (f"「{work['title']}」：" if work else "") + err, group="billing")
                    except Exception:
                        traceback.print_exc()
                if work:
                    _reset_after_job(work)
                    ph = db.get_live(f"live:phase:{work['id']}", "")
                    if ph:
                        err = f"{err}【発生箇所：{ph}】"
                if not finish_job(job["id"], "failed", err[:500]):
                    # 停止ボタンの直後に別の例外で落ちた：停止として扱い、
                    # cancelled を failed で上書きしない（#22）
                    if work:
                        set_stage(work["id"], "cancelled")
                        add_notice(work, "工程が停止ボタンで中断されました。途中まで生成された章は再実行できます。")
                elif work:
                    add_notice(work, f"「{label}」がエラーで終了しました：{str(e)[:80]}"
                                     f"（キューの残り：{_queue_left(work['id'])}件）")
                    if isinstance(e, llm.LoopDetectedError) and not e.saved_log:
                        # 章に紐づかない工程（概要・解析・状態・要約など）でループした場合は
                        # 作品レベルの異常終了ログを成果物に残す
                        try:
                            save_loop_log(work, None, job["kind"], e)
                        except Exception:
                            traceback.print_exc()
                    set_stage(work["id"], "failed")
                    notify(f"【小説ハーネス】「{work['title']}」の工程でエラーが発生しました：{str(e)[:200]}")
            finally:
                llm.USAGE_SINK.set(None)
                llm.CANCEL_CHECK.set(None)
                llm.RETRY_NOTICE.set(None)
                llm.TRUNCATION_NOTICE.set(None)
                llm.CONGESTION_NOTICE.set(None)
                llm.FALLBACK_NOTICE.set(None)
                llm.end_job()
                providers.unpin()
                llm._PHASE_WID.set(None)
                llm.set_call_log_job(None, None)
                if work:
                    for key in (f"live:phase:{work['id']}", f"live:phase_state:{work['id']}",
                                f"live:phase_at:{work['id']}"):
                        db.set_live(key, "")
        except Exception:
            # ワーカースレッド自体は絶対に落とさない（ジョブが running のまま固まる事故を防ぐ）
            traceback.print_exc()
            time.sleep(2)


def recover_stale_jobs():
    """起動時の回収：前プロセスで running のまま残ったジョブを failed に戻す。

    コンテナ再起動で中断されたジョブが running 表示のまま固まるのを防ぐ。
    途中状態のまま実行中ジョブが存在しない作品の stage も failed に戻す。
    """
    for j in db.q("SELECT * FROM jobs WHERE status='running'"):
        db.run("UPDATE jobs SET status='failed', error=?, updated_at=? WHERE id=?",
               ("コンテナ再起動により中断しました。工程を再実行してください。", db.now(), j["id"]))
    for w in db.q("SELECT * FROM works WHERE stage IN ('analyzing','outlining','generating','revising','wait_model')"):
        active = db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('queued','running') LIMIT 1",
                        (w["id"],))
        if not active:
            set_stage(w["id"], "failed")
    # 生成中・修正中のまま残った章も、成果物の有無に応じた状態へ戻す
    reset_stuck_chapters(skip_active=True)


def reset_stuck_chapters(work_id=None, skip_active=False):
    """生成中・修正中のまま残った章を、成果物の有無に応じた状態へ戻す（#55）。

    final があれば final、下書きがあれば generated、どちらも無ければ outlined。
    ただし本文が未完成の印（mark_body_incomplete）が付いた章は、下書きがあっても
    outlined に戻す（短い章や、終了状態・要約の無い章を生成済みにしない）。
    起動時の回復（recover_stale_jobs）と、ワーカーでジョブが失敗・停止した直後に使う。
    工程ごとの except に頼らず、ここで一括して戻す（本文生成・範囲生成・単章生成・
    スレッドモード・2次修正のどれで落ちても効く。今後工程が増えても漏れない）。
    work_id を渡すとその作品だけ。skip_active=True なら実行中・待機中のジョブが
    ある作品は触らない（起動時用。ワーカーの単一スレッドで、落ちたジョブの直後に
    呼ぶ場合は、その作品の章を握っているジョブは他に無いので False でよい）。
    """
    if work_id is None:
        rows = db.q("SELECT * FROM chapters WHERE status IN ('generating','revising')")
    else:
        rows = db.q("SELECT * FROM chapters WHERE work_id=? AND status IN ('generating','revising')",
                    (work_id,))
    for ch in rows:
        if skip_active and db.one("SELECT id FROM jobs WHERE work_id=? AND status IN ('queued','running') LIMIT 1",
                                  (ch["work_id"],)):
            continue
        has_final = db.one("SELECT id FROM artifacts WHERE work_id=? AND chapter_id=? AND kind='final' LIMIT 1",
                           (ch["work_id"], ch["id"]))
        has_draft = db.one("SELECT id FROM artifacts WHERE work_id=? AND chapter_id=? AND kind='draft' LIMIT 1",
                           (ch["work_id"], ch["id"]))
        complete = has_draft and not body_incomplete(ch["id"])
        set_chapter_status(ch["id"], "final" if has_final else ("generated" if complete else "outlined"))


def _reset_after_job(work):
    """失敗・停止したジョブの直後に、その作品で生成中のまま残った章を戻す（#55）。"""
    try:
        reset_stuck_chapters(work["id"])
    except Exception:
        traceback.print_exc()


def start_worker():
    global WORKER_THREAD
    recover_stale_jobs()
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    WORKER_THREAD = t


# --- ジョブ投入（旧 main.py から移設：#16 段階4） ---


def enqueue(work_id: int, kind: str, payload: dict | None = None):
    """ジョブをキューに入れる。同じ作品・工程・対象が実行待ち／実行中なら、
    二重押し（連打・フォーム再送信）による多重ジョブを防ぐため追加しない。
    終了済みの工程は従来どおり再実行できる。"""
    payload_json = db.dumps(payload or {})
    dup = db.one("SELECT id FROM jobs WHERE work_id=? AND kind=? AND payload=?"
                 " AND status IN ('queued','running') LIMIT 1",
                 (work_id, kind, payload_json))
    if dup:
        return
    db.run("INSERT INTO jobs(work_id, kind, status, payload, created_at, updated_at)"
           " VALUES(?,?,'queued',?,?,?)",
           (work_id, kind, payload_json, db.now(), db.now()))


def _active_jobs(work_id):
    """実行中・待機中のジョブ（削除ガード用・#11）。"""
    return db.q("SELECT * FROM jobs WHERE work_id=? "
                "AND status IN ('queued','running') ORDER BY id", (work_id,))
