"""OpenAI互換API（XeStrata）への薄いクライアント。MOCK_LLM=1 で疑似応答に切り替わる。

接続先URLとAPIキーは Web UI の設定画面（DB）優先、環境変数は初期値として使う。
GUI からコンテナを起動しただけでも、後から画面で設定できるようにするため。

生成は原則ストリーミングで受け、本文・thinking の繰り返しループを生成中に
検出したら即座に接続を切る（v1.13〜）。ループ検出時は設定 loop_retry_max
（既定1）まで同じ入力で作り直し、回数を使い切ったら LoopDetectedError で
異常終了する（#144。通信断リトライとは別枠）。
ストリーミング非対応のサーバーでは従来の一括受信に自動でフォールバックし、
そちらでも受信後に同じループ検査を行う。
"""
import contextvars
import json
import os
import re
import threading
import time

import httpx

import providers

ENV_BASE_URL = os.environ.get("STRATA_BASE_URL", "")
ENV_API_KEY = os.environ.get("STRATA_API_KEY", "")
MOCK = os.environ.get("MOCK_LLM", "0") == "1"


def _setting(key):
    try:
        import db
        return db.get_setting(key, "")
    except Exception:
        return ""


def base_url():
    return (_setting("strata_base_url") or ENV_BASE_URL).rstrip("/")


def api_key():
    return _setting("strata_api_key") or ENV_API_KEY


def _headers():
    h = {"Content-Type": "application/json"}
    k = api_key()
    if k:
        h["Authorization"] = f"Bearer {k}"
    return h


# --- 接続先ごとの URL（#41 PR ①）---------------------------------------
# ローカル（XeStrata）は従来どおり {接続先URL}/v1/chat/completions 等。
# 外部（Z.ai は /v1 を含まない）を足すときに、パスの違いをここで吸収する。

def _chat_url():
    return providers.join_url(base_url(), providers.provider_spec("local")["chat_path"])


def _models_url():
    return providers.join_url(base_url(), providers.provider_spec("local")["models_path"])


def _slots_url():
    return providers.join_url(base_url(), providers.provider_spec("local")["slots_path"])


# ジョブ・呼び出し単位の状態は ContextVar で持つ（#8 項目4）。pipeline が
# ジョブ開始時に .set() し、chat() の実行コンテキスト内でのみ見えるため、
# 将来ジョブを並行実行しても互いの状態が混ざらない。

# ジョブ実行中、pipeline がここに集計用コールバックを設定する（usage の記録用）。
USAGE_SINK = contextvars.ContextVar("nh_usage_sink", default=None)

# ジョブ実行中、pipeline がここに「取消要求があるか」を返すコールバックを設定する。
# chat() は生成中もこれを定期的に確認し、取消されたら接続を切って
# JobCancelledError で中断する（従来は工程の合間でしか取消が効かなかった）。
CANCEL_CHECK = contextvars.ContextVar("nh_cancel_check", default=None)

# ジョブ実行中、pipeline がここに「通信断で再試行する」通知用コールバックを
# 設定する（#6）。呼び出し形式：RETRY_NOTICE(attempt, max_retries, wait_s,
# chars_received, phase)。お知らせへの表示に使う。
RETRY_NOTICE = contextvars.ContextVar("nh_retry_notice", default=None)

# ループ検出で作り直すときの通知（#144）。通信断リトライとは別枠。
# 呼び出し形式：LOOP_RETRY_NOTICE(attempt, max_retries, phase)。
LOOP_RETRY_NOTICE = contextvars.ContextVar("nh_loop_retry_notice", default=None)

# 現在の処理フェーズの通知先（pipeline が import 時に一度だけ設定する）。
# chat(phase=...) で渡された「第N章 本文を生成中」等のラベルと状態
# （prefill=読み込み中／gen=生成中／wait=一括受信の応答待ち）を、対象
# ワークスペース ID とともに通知する。ハーネスの画面（サイドバー・現在の
# 作業パネル）が「いま何をしているか」を出すため。
# ※PHASE_SINK だけは ContextVar にしない：import 時にメインスレッドで
# 設定する値がワーカースレッドから見えなくなるため（定数的な扱い）。
PHASE_SINK = None
_PHASE = contextvars.ContextVar("nh_phase", default=None)
_PHASE_WID = contextvars.ContextVar("nh_phase_wid", default=None)


def _phase_report(state):
    phase, wid = _PHASE.get(), _PHASE_WID.get()
    if PHASE_SINK and phase and wid:
        try:
            PHASE_SINK(wid, phase, state)
        except Exception:
            pass


class JobCancelledError(RuntimeError):
    """ユーザーの停止（ジョブ取消）により生成を中断した。"""


def _cancel_requested():
    cb = CANCEL_CHECK.get()
    if not cb:
        return False
    try:
        return bool(cb())
    except Exception:
        return False

# 直近の chat() 呼び出しでモデルが返した thinking（思考過程）。
# XeStrata は message.reasoning_content に入れて返す。本文とは分けて保持する。
LAST_THINKING = contextvars.ContextVar("nh_last_thinking", default="")


class LoopDetectedError(RuntimeError):
    """生成テキスト（本文または thinking）が繰り返しループに入ったため異常終了する。

    where: "本文" / "thinking"、unit: 繰り返し単位の抜粋、repeats: 推定繰り返し回数、
    chars: 検出時点の累積文字数、content_text / think_text: 検出時点の全文（ログ用）。
    rule: detect_loop のルール（A〜D。不明なら None）。
    saved_log: pipeline 側でログ成果物を保存済みなら True（二重保存防止）。
    """

    def __init__(self, where, info, content_text, think_text):
        self.where = where
        self.unit = info.get("unit", "")
        self.repeats = info.get("repeats", 0)
        self.chars = info.get("chars", 0)
        self.rule = info.get("rule") or None
        self.content_text = content_text or ""
        self.think_text = think_text or ""
        self.saved_log = False
        unit_disp = self.unit.replace("\n", " ")[:40]
        super().__init__(
            f"生成ループを検出したため異常終了しました（対象：{where}、"
            f"繰り返し単位「{unit_disp}…」が約{self.repeats}回、{self.chars}文字時点で検出）")


def _is_property_line(s):
    """「- 所持品: 特記なし」のようなキー：値の項目行かどうか。

    状態シート等では人物ごとに同じ項目行が正当に繰り返されるため、
    ループ判定（ルールA・C）の対象から外す（2026-11-18 の誤検出対策）。
    """
    s = s.strip()
    if re.match(r"^[-・*●]\s*[^:：。！？]{1,12}[:：]", s):
        return True
    return len(s) <= 24 and re.match(r"^[^:：。！？]{1,10}[:：]", s) is not None


# thinking でルールCを発火させる条件（本文は回数だけで判定する）
_THINK_REPEAT_SHARE = 0.25   # 5回以上出たフレーズが、直近4000字に占める割合
_THINK_REPEAT_COUNT = 15     # 占める割合が小さくても止める回数


def detect_loop(text, thinking=False):
    """テキスト末尾の繰り返しループを検出する。検出したら dict、なければ None。

    判定は保守的（通常の小説本文・思考ではまず発火しない強さ）：
    A) 同じ文（10字以上）が6回以上連続する
    B) 末尾が周期 p（8〜600字）の繰り返しで、800字以上の区間がその周期で一致する
       （繰り返し回数4回以上に相当する長さがある場合のみ）
    C) 短いフレーズ（10字以上）が直近4000字以内に5回以上再出現する
       （連続していなくてもよい。会話のたびに同じ台詞が戻るタイプのループ対策）
    D) 数字だけが違う行が6行以上連続する（「931 30」「932 30」のような
       カウンタ型の数値ループ。数字が増えていくため完全一致にならず、
       ルールA〜Cをすり抜ける。数字を伏せた形が同じ行の連続で判定する）
    ただし「- 所持品: 特記なし」のような項目行は、状態シートで人物ごとに
    繰り返されるのが正常なため、ルールA・C・Dの数え上げから除外する。

    thinking=True（思考の検査）では、ルールCを回数だけで発火させない。校正などの
    思考は、直し方を比べるために原文の同じ文を何度も引用するのが正常なため。
    5回以上出たフレーズの合計が直近4000字の 25% 以上を占めるか、同じフレーズが
    15回以上出たときだけループとみなす。ルールA・B・Dは本文と同じ。
    """
    if not text:
        return None
    # D) 数字だけが違う行の連続（短いテキストでも判定できるため長さゲートの前に行う）
    run_key, run = None, 0
    for ln in text[-4000:].split("\n"):
        s = ln.strip()
        if (not s or _is_property_line(s)
                or not re.search(r"[0-9０-９]", s)):
            run_key, run = None, 0
            continue
        key = re.sub(r"[0-9０-９]+", "#", s)
        if len(key) < 3:
            run_key, run = None, 0
            continue
        run = run + 1 if key == run_key else 1
        run_key = key
        if run >= 6:
            return {"rule": "D", "unit": key, "repeats": run, "chars": len(text)}
    if len(text) < 500:
        return None
    tail = text[-4000:]
    # A) 文単位の連続繰り返し
    units = [u.strip() for u in re.split(r"(?<=[。！？])|\n", tail)]
    units = [u for u in units if len(u) >= 10 and not _is_property_line(u)]
    run, prev = 0, None
    for u in units:
        run = run + 1 if u == prev else 1
        prev = u
        if run >= 6:
            return {"rule": "A", "unit": u, "repeats": run, "chars": len(text)}
    # C) 短いフレーズの高頻度再出現（鍵括弧内も区切りに含める）
    counts = {}
    for s in re.split(r"[。！？\n「」『』]", tail):
        s = s.strip()
        if len(s) >= 10 and not _is_property_line(s):
            counts[s] = counts.get(s, 0) + 1
    repeated = {s: c for s, c in counts.items() if c >= 5}
    if repeated:
        unit = max(repeated, key=repeated.get) if thinking else next(iter(repeated))
        share = sum(len(s) * c for s, c in repeated.items()) / len(tail)
        if (not thinking or share >= _THINK_REPEAT_SHARE
                or repeated[unit] >= _THINK_REPEAT_COUNT):
            return {"rule": "C", "unit": unit, "repeats": repeated[unit], "chars": len(text)}
    # B) 周期的な繰り返し（末尾区間が p 字シフトした自分自身と一致）
    n = len(text)
    for length in (2400, 1600, 800):
        if n <= length:
            continue
        seg = text[-length:]
        for p in range(8, 601):
            if length < p * 4 or n - length - p < 0:
                continue
            if seg == text[-length - p:-p]:
                return {"rule": "B", "unit": text[-p:], "repeats": max(2, length // p),
                        "chars": len(text)}
    return None


class _StreamUnsupported(Exception):
    """ストリーミング受信が使えない（一括受信にフォールバックする）。"""


class _StreamInterrupted(RuntimeError):
    """ストリーミング受信が途中切断した（#6：リトライ対象）。

    メッセージは従来の RuntimeError と同じ形。受信済み文字数を保持し、
    再試行のお知らせで「切断までに受信していた文字数」を出すために使う。
    """

    def __init__(self, message, chars=0):
        super().__init__(message)
        self.chars = chars


def _split_thinking(message):
    """message から (本文, thinking) を取り出す。

    reasoning_content フィールドがあればそれを thinking とし、なければ
    content 内の <think>...</think> を分離する（サーバーの返し方の違いを吸収）。
    """
    content = message.get("content") or ""
    think = message.get("reasoning_content") or message.get("reasoning") or ""
    if not think and "<think>" in content:
        import re as _re
        m = _re.search(r"<think>(.*?)</think>", content, _re.S)
        if m:
            think = m.group(1).strip()
            content = _re.sub(r"<think>.*?</think>", "", content, flags=_re.S).strip()
    return content, think


def reasoning_budget():
    """設定画面の思考予算（トークン）。0 ならサーバー任せ（指定なし）。"""
    try:
        return int(_setting("reasoning_budget_tokens") or 0)
    except ValueError:
        return 0


def _retry_int(name, default):
    try:
        return max(0, int(_setting(name) or default))
    except (TypeError, ValueError):
        return default


def retry_max():
    """通信断リトライの最大回数（#6、設定 llm_retry_max、既定2）。"""
    return _retry_int("llm_retry_max", 2)


def loop_retry_max():
    """ループ検出時の作り直し最大回数（#144、設定 loop_retry_max、既定1。0で無効）。"""
    return _retry_int("loop_retry_max", 1)


def _resolved_send_model(model):
    """chat() が実際に送るモデル。auto なら current_model()、外部ならフォールバック後。"""
    if model in (None, "", "auto"):
        model = current_model()
    try:
        if providers.is_external(providers.active_provider_id()):
            return _effective(model)
    except Exception:
        pass
    return model


def _loop_retry_limit(model=None):
    """実際に使うループ作り直し回数。課金モデルでは通信断リトライと同様に最大1回。

    判定は current_model() ではなく、この呼び出しで送るモデルに合わせる。
    """
    n = loop_retry_max()
    try:
        pid = providers.active_provider_id()
        send_model = _resolved_send_model(model)
        if providers.is_external(pid) and providers.is_billable(pid, send_model):
            return min(n, 1)
    except Exception:
        pass
    return n


def retry_wait(attempt):
    """attempt 回目の再試行までの待ち秒（#6）。

    1回目は llm_retry_wait_1（既定60）、2回目以降は llm_retry_wait_2（既定300）。
    XeStrata の再起動やモデル読み込みは数分かかるため、既定は長めにしてある。
    """
    if attempt <= 1:
        return _retry_int("llm_retry_wait_1", 60)
    return _retry_int("llm_retry_wait_2", 300)


def _is_retryable(e):
    """通信断リトライの対象か（#6）。対象は接続失敗・途中切断・502/503/504 のみ。
    接続先 URL の形式誤りなど、設定の誤りによる失敗は対象外。

    httpx.TimeoutException は HTTPError のサブクラスだが、長時間待った
    タイムアウトまで再試行しないよう明示的に除外する。ループ検出と
    ユーザーの停止も、この通信断リトライでは再試行しない
    （ループの作り直しは loop_retry_max の別枠・#144）。
    """
    if isinstance(e, (JobCancelledError, LoopDetectedError)):
        return False
    if isinstance(e, httpx.TimeoutException):
        return False
    if isinstance(e, _StreamInterrupted):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        return e.response is not None and e.response.status_code in (502, 503, 504)
    # 設定の誤り（接続先 URL の http/https の書き間違い等）や送る側の不正は、
    # 待っても直らないので再試行しない（既定で計約6分待ってから失敗していた）
    if isinstance(e, (httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
        return False
    return isinstance(e, httpx.TransportError)


def _wait_before_retry(wait_s):
    """再試行までの待機（#6）。小刻みに取消を確認し、停止されたら中断する。"""
    end = time.time() + wait_s
    while True:
        if _cancel_requested():
            raise JobCancelledError("ユーザーにより停止されました")
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(1.0, left))


# --- 呼び出しごとの計測ログ（#73 段階1）-------------------------------------
# llm.chat 1回ごとに、工程・モデル・入出力のトークン数・時間を1行の JSON として
# 追記する。プロンプト・出力本文・API へ送る内容は変えない。記録の失敗で生成を
# 止めないよう、書き込みの例外は握りつぶす。
# 置き場所は環境変数 LLM_CALL_LOG。未設定なら DB と同じフォルダの llm_calls.jsonl。
# LLM_CALL_LOG=0（off/false）で記録しない。
# 10MiB を超える前に切り替え、現在のファイルと .1〜.3 の計4ファイルまで保持する。
_CALL_LOG_LOCK = threading.Lock()
_CALL_REC = contextvars.ContextVar("nh_call_rec", default=None)
# 実行中のジョブの作品 ID とジョブ ID（#97 段階0）。ワーカーがジョブ開始時に設定し、
# 終了時に None へ戻す。ジョブ以外からの呼び出し（画面からの確認など）は None のまま。
_CALL_JOB = contextvars.ContextVar("nh_call_job", default=None)


def set_call_log_job(work_id, job_id):
    """以降の llm.chat の計測ログに残す作品 ID・ジョブ ID を設定する。"""
    _CALL_JOB.set((work_id, job_id))


def call_log_path():
    v = os.environ.get("LLM_CALL_LOG", "").strip()
    if v.lower() in ("0", "off", "false", "no"):
        return ""
    if v:
        return v
    try:
        import db
        return os.path.join(os.path.dirname(db.DB_PATH) or ".", "llm_calls.jsonl")
    except Exception:
        return ""


_CALL_LOG_MAX_BYTES = 10 * 1024 * 1024  # 1ファイルの上限
_CALL_LOG_BACKUPS = 3  # .1 〜 .3 まで残し、それより古いものは消す


def _call_log_start(phase, system, user):
    path = call_log_path()
    if not path:
        return None
    t0 = time.monotonic()
    rec = {"t0": t0, "path": path, "phase": phase,
           "input_chars": len(system or "") + len(user or ""),
           "attempts": 0, "attempt_t0": t0,
           "first_token_at": None, "responses": [],
           "loop_retries": 0, "loop_err": None}
    _CALL_REC.set(rec)
    return rec


def _call_log_attempt():
    """送受信の試行を1回分開始する。TTFT は試行ごとに取り直す。"""
    rec = _CALL_REC.get()
    if rec is not None:
        if rec["attempts"]:
            rec["attempt_t0"] = time.monotonic()
            rec["first_token_at"] = None
        rec["attempts"] += 1


def _call_log_first_token():
    rec = _CALL_REC.get()
    if rec is not None and rec["first_token_at"] is None:
        rec["first_token_at"] = time.monotonic()


def _call_log_ttft(rec):
    first = rec["first_token_at"]
    return round(first - rec["attempt_t0"], 3) if first is not None else None


def _call_log_response(j, req_chars=0):
    rec = _CALL_REC.get()
    if rec is not None and isinstance(j, dict):
        # 応答ごとに、その試行の TTFT と入力字数を一緒に残す（応答自体は書き換えない）
        rec["responses"].append((j, req_chars, _call_log_ttft(rec)))


def _int_or_none(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _estimate_tokens(j, req_chars=0):
    """usage を取り出し、欠けている入力・出力トークン数をそれぞれ推定する。
    jobs.usage（_report_usage）と計測ログで共通に使う。
    """
    u = j.get("usage") or {}
    pt, ct = u.get("prompt_tokens"), u.get("completion_tokens")
    estimated = False
    stream = j.get("_stream") or {}
    if not isinstance(pt, int) and req_chars:
        pt = round(req_chars / 1.5)  # 日本語は概ね 1.5字/トークンで推定
        estimated = True
    if not isinstance(ct, int):
        if stream.get("chunks"):
            ct = int(stream["chunks"])  # 1チャンク≒1トークンとして数える
            estimated = True
        else:
            try:
                msg = j["choices"][0]["message"]
                out_chars = len(msg.get("content") or "") + len(msg.get("reasoning_content") or "")
            except Exception:
                out_chars = 0
            if out_chars:
                ct = round(out_chars / 1.5)
                estimated = True
    return pt, ct, estimated


def _call_log_rotate(path, incoming):
    """次の1行で上限を超えるなら、古いファイルを順にずらす（_CALL_LOG_LOCK 内で呼ぶ）。"""
    try:
        size = os.path.getsize(path)
    except FileNotFoundError:
        return
    if size == 0 or size + incoming <= _CALL_LOG_MAX_BYTES:
        return
    for i in range(_CALL_LOG_BACKUPS - 1, 0, -1):
        src = f"{path}.{i}"
        if os.path.exists(src):
            os.replace(src, f"{path}.{i + 1}")
    os.replace(path, f"{path}.1")


def _call_log_finish(rec, model, ok, error=None):
    """記録を1行書き出す。"""
    _CALL_REC.set(None)
    if rec is None:
        return
    path = rec["path"]
    try:
        end = time.monotonic()
        prompt = completion = reasoning = cached = None
        estimated = False
        finish = None
        resp_model = None
        ttft = _call_log_ttft(rec)
        discarded = 0
        # 通信断などで途中まで受信した試行も _report_usage に来る。最後の応答
        # （成功した試行）だけを使い、再試行分を二重に数えない
        responses = rec["responses"]
        for prev, prev_chars, _ in responses[:-1]:
            _, prev_ct, _ = _estimate_tokens(prev, prev_chars)
            if isinstance(prev_ct, int):
                discarded += prev_ct
        if responses:
            j, req_chars, ttft = responses[-1]
            u = j.get("usage") or {}
            pt, ct, estimated = _estimate_tokens(j, req_chars)
            prompt = pt if isinstance(pt, int) else None
            completion = ct if isinstance(ct, int) else None
            details = u.get("completion_tokens_details") or {}
            reasoning = _int_or_none(details.get("reasoning_tokens", u.get("reasoning_tokens")))
            pdetails = u.get("prompt_tokens_details") or {}
            cached = _int_or_none(pdetails.get("cached_tokens"))
            if cached is None:
                # llama.cpp 系の timings.cache_n（キャッシュから再利用した入力トークン）
                cached = _int_or_none((j.get("timings") or {}).get("cache_n"))
            finish = (j.get("_stream") or {}).get("finish_reason")
            if finish is None:
                try:
                    finish = j["choices"][0].get("finish_reason")
                except (KeyError, IndexError, TypeError, AttributeError):
                    finish = None
            if j.get("model"):
                resp_model = j.get("model")
        try:
            pid = "mock" if MOCK else providers.active_provider_id()
        except Exception:
            pid = None
        job_ids = _CALL_JOB.get() or (None, None)
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "work_id": job_ids[0],
            "job_id": job_ids[1],
            "phase": rec["phase"],
            "provider": pid,
            "model": resp_model or model,
            "input_chars": rec["input_chars"],
            "prompt_tokens": prompt,
            "cached_tokens": cached,
            "completion_tokens": completion,
            "reasoning_tokens": reasoning,
            # 送った思考の強さ（#97 H）。指定なし・外部の接続先では null
            "reasoning_effort": rec.get("effort"),
            "estimated": estimated,
            # トークン数と同じ試行について、その試行の開始から最初のトークンまでの秒数
            # （初回は chat の開始から）。total_s は再試行の待ちも含めた全体の秒数
            "ttft_s": ttft,
            "total_s": round(end - rec["t0"], 3),
            "attempts": max(rec["attempts"], len(responses)),
            "discarded_completion_tokens": discarded,
            "finish_reason": finish,
            "ok": ok,
            "loop_retries": rec.get("loop_retries") or 0,
        }
        if error:
            row["error"] = error
        loop_err = rec.get("loop_err")
        # 最終的な失敗理由がループのときだけ書く。作り直し後の停止・通信断・課金上限では付けない
        if error == "LoopDetectedError" and isinstance(loop_err, LoopDetectedError):
            row["loop_where"] = loop_err.where
            row["loop_rule"] = loop_err.rule
            row["content_chars"] = len(loop_err.content_text or "")
            row["thinking_chars"] = len(loop_err.think_text or "")
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with _CALL_LOG_LOCK:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            _call_log_rotate(path, len(line.encode("utf-8")))
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _report_usage(j, max_tokens, req_chars=0):
    """API応答の usage を取り出して USAGE_SINK に渡す。

    thinking（reasoning）トークンは、サーバーが usage に内訳を含めて返す場合だけ分かる。
    返らないサーバーでは reasoning_tokens=None になり、表示側は出力トークン総数で代替する。
    ストリーミング応答に usage / timings が含まれないサーバー（XeStrata 等）では、
    サイドバーの Fill・速度が永遠に更新されなくなるため、リクエスト文字数と
    受信チャンク数から推定して埋める（rec["estimated"]=True で区別する）。
    """
    _call_log_response(j, req_chars)
    sink = USAGE_SINK.get()
    if not sink:
        return
    u = j.get("usage") or {}
    details = u.get("completion_tokens_details") or {}
    rt = details.get("reasoning_tokens", u.get("reasoning_tokens"))
    # llama.cpp 系サーバーが返す処理速度（プリフィル／デコード）。無いサーバーでは None。
    tm = j.get("timings") or {}
    pre = tm.get("prompt_per_second") if isinstance(tm.get("prompt_per_second"), (int, float)) else None
    dec = tm.get("predicted_per_second") if isinstance(tm.get("predicted_per_second"), (int, float)) else None
    pt, ct, estimated = _estimate_tokens(j, req_chars)
    stream = j.get("_stream") or {}
    if dec is None and stream.get("seconds") and isinstance(ct, int) and stream["seconds"] > 1:
        dec = ct / stream["seconds"]
        estimated = True
    rec = {
        "prompt_tokens": pt if isinstance(pt, int) else None,
        "completion_tokens": ct if isinstance(ct, int) else None,
        "reasoning_tokens": rt if isinstance(rt, int) else None,
        "prefill_tps": pre,
        "decode_tps": dec,
        "max_tokens": max_tokens,
        "model": j.get("model"),
        "estimated": estimated,
    }
    try:
        sink(rec)
    except Exception:
        pass


_MODEL_CACHE = {"at": 0.0, "value": None, "busy": False}
_PROBE_LOCK = threading.Lock()


def _probe(cache, ttl, fetch, nonblocking):
    """推論サーバーへの状態確認（/v1/models・/slots）をキャッシュ付きで行う。

    nonblocking=True（画面の表示用）では、キャッシュが古くても前回の値をすぐ返し、
    取り直しは裏のスレッドで1本だけ走らせる。推論サーバーが長いプロンプトの
    読み込みなどで応答しないとき、ページを開くたびにタイムアウトまで待たせないため。
    まだ一度も確かめていない（起動直後）ときだけは、その場で確かめる。
    nonblocking=False（モデル切替の検知など）は従来どおり、その場で確かめる。
    """
    now = time.time()
    if now - cache["at"] < ttl:
        return cache["value"]
    if nonblocking and cache["at"] > 0:
        with _PROBE_LOCK:
            start = not cache["busy"]
            cache["busy"] = True
        if start:
            def run():
                try:
                    v = fetch()
                    cache.update(at=time.time(), value=v)
                finally:
                    cache["busy"] = False
            threading.Thread(target=run, daemon=True).start()
        return cache["value"]
    value = fetch()
    cache.update(at=time.time(), value=value)
    return value


def _fetch_loaded_model():
    try:
        r = httpx.get(_models_url(), headers=_headers(), timeout=2)
        r.raise_for_status()
        data = r.json().get("data", [])
        return str(data[0].get("id", "")) if data else ""
    except Exception:
        return None


def loaded_model(nonblocking=False):
    """現在ロードされているモデルIDを返す。サーバーに届かない場合は None、
    届くがモデル未ロードの場合は ""。
    結果は10秒キャッシュし、確認のタイムアウトも2秒に絞る。推論サーバーが
    落ちているときに、画面表示のたびに接続待ちで固まらないようにするため。
    画面からは nonblocking=True で呼ぶ（_probe を参照）。"""
    if MOCK:
        return os.environ.get("MOCK_LOADED_MODEL", "mock-q3")
    pid = providers.active_provider_id()
    if providers.is_external(pid):
        # 外部は「ロード」の概念が無い：HTTP を打たず、設定のモデルを返す（#41 PR ②）。
        # フォールバック中は live:effective_model（統合仕様26）
        return providers.display_model(pid)
    if not base_url():
        return None
    return _probe(_MODEL_CACHE, 10, _fetch_loaded_model, nonblocking)


# 外部の2次修正中だけ、使うモデルを差し替える（pipeline が .set() して戻す）。
# ローカルはモデル切替をサーバー側で行うため使わない（#41 PR ②）。
MODEL_OVERRIDE = contextvars.ContextVar("nh_model_override", default=None)


# ジョブ中のフォールバック（統合仕様10・12・27）：{要求したモデル: 切り替え先}。
# 実行に使う正はこの ContextVar。ワーカーがジョブ開始時に {} へ戻し（begin_job）、
# 終了時に消す（end_job）。表示用には live:effective_model も書く（統合仕様26）
FALLBACK = contextvars.ContextVar("nh_fallback", default=None)


def _effective(model):
    return (FALLBACK.get() or {}).get(model, model)


def begin_job():
    """ジョブ開始時の初期化（claim_job の直後に呼ぶ）。次のジョブは 4.7 から始まる。"""
    FALLBACK.set({})
    try:
        db_set_live("live:effective_model", "")
    except Exception:
        pass


def end_job():
    """ジョブ終了時（成功・失敗・停止のすべて）の後始末。"""
    FALLBACK.set(None)
    try:
        db_set_live("live:effective_model", "")
    except Exception:
        pass


def db_set_live(key, value):
    import db
    db.set_live(key, value)


def current_model():
    """API が現在サーブしているモデルID（相手先API準拠）。"""
    if not MOCK and providers.external_active():
        pid = providers.active_provider_id()
        return _effective(MODEL_OVERRIDE.get() or providers.model(pid))
    m = loaded_model()
    return m if m else "strata"


_SLOTS_CACHE = {"at": 0.0, "value": None, "busy": False}


def _fetch_slots():
    value = None
    try:
        r = httpx.get(_slots_url(), headers=_headers(), timeout=2)
        r.raise_for_status()
        data = r.json()
        if isinstance(data, list):
            if not data:
                value = {"n_prompt_tokens": 0, "n_ctx": 0, "is_processing": False}
            else:
                s = data[0]
                n_ctx = int(s.get("n_ctx") or 0)
                if n_ctx:
                    value = {"n_prompt_tokens": int(s.get("n_prompt_tokens") or 0),
                             "n_ctx": n_ctx,
                             "is_processing": bool(s.get("is_processing"))}
    except Exception:
        value = None
    return value


def slots_status(nonblocking=False):
    """GET /slots の実測：推論サーバーが今保持しているコンテキスト量。
    {"n_prompt_tokens": 使用量, "n_ctx": 窓, "is_processing": 処理中か} を返す。
    モデル未ロード（空リスト）の場合は n_ctx=0 で返す。サーバーに届かない、
    または /slots が無い・形式が違う場合は None（表示側は前回値にフォールバック）。
    結果は5秒キャッシュし、タイムアウトは2秒（表示を待たせないため）。"""
    if MOCK:
        try:
            return {"n_prompt_tokens": int(os.environ.get("MOCK_SLOTS_PROMPT", "0") or 0),
                    "n_ctx": int(os.environ.get("MOCK_SLOTS_CTX", "262144") or 0),
                    "is_processing": os.environ.get("MOCK_SLOTS_BUSY", "") == "1"}
        except ValueError:
            return None
    if providers.external_active():
        return None  # 外部に /slots は無い（表示側は推定値にフォールバック）
    if not base_url():
        return None
    return _probe(_SLOTS_CACHE, 5, _fetch_slots, nonblocking)


# chat(body=True) で呼ばれた本文系呼び出しの間だけ True（#8：ContextVar 化）。
_BODY_CALL = contextvars.ContextVar("nh_body_call", default=False)


def _check_loops(content, think):
    """本文・thinking の両方を検査し、ループがあれば LoopDetectedError を投げる。

    設定で無効化できる：loop_detect=0 で全停止、loop_body_only=1 で本文系
    呼び出し（chat の body=True）のみ検査する（状態シート等の構造化出力を守る）。
    """
    if _setting("loop_detect") == "0":
        return
    if _setting("loop_body_only") == "1" and not _BODY_CALL.get():
        return
    info = detect_loop(think, thinking=True)
    if info:
        raise LoopDetectedError("thinking", info, content, think)
    info = detect_loop(content)
    if info:
        raise LoopDetectedError("本文", info, content, think)


def _chat_streaming(payload, model, max_tokens, timeout_s, progress=None,
                    url=None, headers=None, strict=False, meter=None):
    """ストリーミング受信。戻り値は応答 JSON 相当の dict（message を組み立て済み）。

    生成中に一定量（200字）たまるたびループ検査と進捗通知（progress）をし、
    ループを検出したら接続を切って LoopDetectedError を投げる。
    ストリーミングが使えない応答（エラー応答、空応答、SSE でない形式など）の
    場合は _StreamUnsupported を投げ、呼び出し側が一括受信にフォールバックする。

    strict=True は外部の接続先用（#41 仕様33）：一括受信への切り替えをせず、
    200 以外は本文の error.code を読んで ExternalAPIError を投げる。
    最初のチャンク前のタイムアウトは混雑（kind="congestion"）として扱う。
    timeout_s は無通信の上限（httpx の read タイムアウト）として使う。
    url／headers を省略したらローカルの URL・ヘッダ（従来どおり）。
    meter（dict）を渡すと、受信した本文＋思考の文字数（"chars"）と usage（"usage"）を
    受信のたびに書き込む。どの終わり方（成功・切断・ループ検出・停止）でも、
    呼び出し側が受信量を数えられるようにするため（#41 ④ 課金ガード）。
    """
    body = dict(payload)
    body["stream"] = True
    body["stream_options"] = {"include_usage": True}
    content_parts, think_parts = [], []
    content_len = think_len = 0
    phase_gen = False
    checked_content = checked_think = 0
    cancel_mark = 0
    cancel_clock = time.time()
    usage = None
    timings = None
    finish_reason = None
    chunks = 0
    done = False
    started = time.time()

    def _report_partial():
        # 失敗した試行の使用量も実消費として加算する（#6）。途中チャンクの usage は
        # 成功経路の _report_usage まで到達しないため、受信済み分を報告する
        partial = {"model": model,
                   "choices": [{"message": {"content": "".join(content_parts),
                                            "reasoning_content": "".join(think_parts)}}],
                   "_stream": {"chunks": chunks, "seconds": time.time() - started}}
        if usage:
            partial["usage"] = usage
        if timings:
            partial["timings"] = timings
        _report_usage(partial, max_tokens,
                      req_chars=sum(len(m.get("content") or "")
                                    for m in payload.get("messages", [])))

    try:
        # 接続タイムアウトだけ短く切る（#6：接続失敗を早く検知して再試行するため）
        with httpx.Client(timeout=httpx.Timeout(timeout_s, connect=10.0)) as client:
            with client.stream("POST", url or _chat_url(),
                               headers=headers or _headers(), json=body) as r:
                if r.status_code != 200:
                    raw = r.read()
                    if strict:
                        raise _external_error(r.status_code, raw)
                    raise _StreamUnsupported(f"status {r.status_code}")
                if "application/json" in (r.headers.get("content-type") or ""):
                    # ストリーム指定を無視して一括 JSON が返ってきた場合はそのまま使う
                    j = json.loads(r.read().decode("utf-8"))
                    if strict:
                        _raise_if_external_error(j)
                    return j
                for line in r.iter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        done = True
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    chunks += 1
                    if strict and chunk.get("error"):
                        # 受け付けた後の失敗をストリーム内で返す接続先がある（#47）
                        raise _external_error_from(200, chunk.get("error"))
                    if chunk.get("error"):
                        # ローカル（XeStrata）も、生成中にエンジンが落ちるとストリーム内で
                        # error を返して正常に閉じる。途中までの本文を完成扱いにしない
                        err = chunk["error"]
                        kind = err.get("type") if isinstance(err, dict) else None
                        detail = str((err.get("message") if isinstance(err, dict) else err) or "")[:200]
                        msg = f"推論サーバーが生成中にエラーを返しました：{detail}"
                        _report_partial()
                        if kind in (None, "server_error"):
                            raise _StreamInterrupted(msg, chars=content_len + think_len)
                        raise RuntimeError(msg)  # 要求側の誤りなど、再試行しても直らないもの
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                        if meter is not None:
                            meter["usage"] = usage
                    if chunk.get("timings"):
                        timings = chunk["timings"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    if choices[0].get("finish_reason"):
                        finish_reason = choices[0]["finish_reason"]
                    delta = choices[0].get("delta") or {}
                    c = delta.get("content") or ""
                    t = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if c:
                        content_parts.append(c)
                        content_len += len(c)
                    if t:
                        think_parts.append(t)
                        think_len += len(t)
                    if meter is not None and (c or t):
                        meter["chars"] = meter.get("chars", 0) + len(c) + len(t)
                    if (c or t) and not phase_gen:
                        # 最初のチャンクが届いた＝読み込み（プリフィル）完了、生成開始。
                        phase_gen = True
                        _call_log_first_token()
                        _phase_report("gen")
                    if content_len - checked_content >= 200 or think_len - checked_think >= 200:
                        checked_content, checked_think = content_len, think_len
                        _check_loops("".join(content_parts), "".join(think_parts))
                        if progress:
                            try:
                                progress("".join(content_parts), "".join(think_parts))
                            except Exception:
                                pass
                    if (content_len + think_len - cancel_mark >= 200
                            or time.time() - cancel_clock >= 2.0):
                        cancel_mark = content_len + think_len
                        cancel_clock = time.time()
                        if _cancel_requested():
                            raise JobCancelledError("ユーザーにより停止されました")
    except LoopDetectedError:
        # 途中までの使用量を計測ログと USAGE_SINK に残してから投げる（#144）。
        # 外部（strict）でも同じ _chat_streaming を通るので、ここで記録する
        _report_partial()
        raise
    except (_StreamUnsupported, JobCancelledError, ExternalAPIError):
        raise
    except httpx.HTTPError as e:
        nothing = chunks == 0 and not content_parts and not think_parts
        if strict and nothing:
            if isinstance(e, httpx.TimeoutException):
                # 最初のトークン前のタイムアウト＝混雑（仕様33。再試行は PR ③ の層）
                raise ExternalAPIError("congestion", None, "first_token_timeout",
                                       f"最初の応答が {timeout_s:.0f} 秒以内に届きませんでした")
            raise  # 接続失敗など：一括受信に切り替えず、そのまま投げる
        if isinstance(e, httpx.TimeoutException) and not strict:
            # タイムアウトはリトライ対象外（#6）。従来どおりの形で投げる
            if chunks == 0 and not content_parts and not think_parts:
                raise _StreamUnsupported(str(e))
            raise RuntimeError(f"ストリーミング受信が中断しました：{e}")
        if chunks == 0 and not content_parts and not think_parts:
            raise _StreamUnsupported(str(e))
        _report_partial()
        raise _StreamInterrupted(f"ストリーミング受信が中断しました：{e}",
                                 chars=content_len + think_len)
    if chunks == 0 and not content_parts and not think_parts:
        if strict:
            raise ExternalAPIError("other", 200, None, "応答が空でした")
        raise _StreamUnsupported("empty stream")
    if not strict and not done and not finish_reason:
        # 終わりの合図（[DONE]・finish_reason）が無いまま閉じた＝途中で切れた
        _report_partial()
        raise _StreamInterrupted("ストリーミング受信が終わりの合図なしに途中で閉じました",
                                 chars=content_len + think_len)
    j = {"model": model,
         "choices": [{"message": {"content": "".join(content_parts),
                                  "reasoning_content": "".join(think_parts)}}]}
    if usage:
        j["usage"] = usage
    if timings:
        j["timings"] = timings
    j["_stream"] = {"chunks": chunks, "seconds": time.time() - started,
                    "finish_reason": finish_reason}
    return j


def _chat_once(payload, timeout_s):
    """一括受信（フォールバック用）。別スレッドで待ち受け、取消されたら
    クライアントを閉じて接続を切り、JobCancelledError で中断する。"""
    import threading
    box = {}

    def run():
        try:
            with httpx.Client(timeout=httpx.Timeout(timeout_s, connect=10.0)) as client:
                box["client"] = client
                r = client.post(_chat_url(),
                                headers=_headers(), json=payload)
                r.raise_for_status()
                box["j"] = r.json()
        except Exception as e:  # 取消で閉じた場合のエラーも含む（呼び出し側で判定）
            box["err"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    while t.is_alive():
        t.join(0.5)
        if _cancel_requested():
            client = box.get("client")
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            raise JobCancelledError("ユーザーにより停止されました")
    if "err" in box:
        raise box["err"]
    return box["j"]


# 思考の強さ（reasoning_effort）を変えられる工程（#97 H）：キー → 画面の表示名
EFFORT_STEPS = {
    "outline": "章概要・修正概要・展開計画",
    "design": "生成指示書・文書解析・最終チェック",
    "body": "本文生成・書き足し",
    "state": "状態更新・要約",
    "revise": "2次修正",
    "term": "用語チェック",
}
EFFORT_VALUES = ("low", "medium", "high")
# phase の表示用ラベル → 工程。上から順に見て、最初に含まれる語で決める
# （初期状態の抽出は文書解析の一部なので、状態より先に見る）
_EFFORT_WORDS = (("用語", "term"), ("2次修正", "revise"), ("初期状態", "design"),
                 ("状態", "state"), ("要約", "state"), ("本文", "body"), ("指示書", "design"), ("解析", "design"),
                 ("最終チェック", "design"), ("概要", "outline"), ("計画", "outline"))


def effort_step(phase):
    """phase のラベルから、思考の強さの設定をどの工程で引くかを返す。分からなければ None。"""
    for word, step in _EFFORT_WORDS:
        if word in (phase or ""):
            return step
    return None


def reasoning_effort(phase):
    """その工程に設定した思考の強さ。空文字ならサーバー任せ（何も送らない）。"""
    step = effort_step(phase)
    value = _setting(f"reasoning_effort_{step}") if step else ""
    return value if value in EFFORT_VALUES else ""


def build_payload(model, system, user, max_tokens, temperature, effort=""):
    """ローカル（XeStrata）へ送る chat/completions の本文を組み立てる（#41 PR ①）。

    reasoning_budget_tokens は llama.cpp 系の独自パラメータなので、ローカルにだけ
    付ける。外部の接続先は PR ② で別の組み立て（思考の切替など）を足す。
    effort（思考の強さ、#97 H）も、指定があるときにローカルにだけ付ける。
    """
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    rb = reasoning_budget()
    if rb > 0:
        payload["reasoning_budget_tokens"] = rb
    if effort:
        payload["reasoning_effort"] = effort
    return payload


def _transport_local(payload, model, max_tokens, timeout_s, progress=None, phase=None):
    """ローカル（XeStrata）との送受信（#41 PR ①：chat() から切り出し。挙動は従来どおり）。

    ストリーミングで受け、非対応・200 以外・最初のチャンク前のタイムアウトでは
    一括受信（_chat_once）に切り替える（モデル読み込み中の 503 などへの対応）。
    一時的な通信断（接続失敗・途中切断・502/503/504）は、この関数全体を覆って
    再試行する（#6）。502 等は _chat_streaming の _StreamUnsupported 経由で
    一括受信に落ちた先で起きるため、streaming 側だけでは足りない。

    外部の接続先はこの作りを使わない（429 の同一要求を即座に送り直してしまうため・
    仕様33）。PR ② で別の送受信（_transport_external）を足す。
    """
    max_retries = retry_max()
    attempt = 0
    while True:
        _call_log_attempt()
        try:
            try:
                return _chat_streaming(payload, model, max_tokens, timeout_s, progress=progress)
            except _StreamUnsupported:
                _phase_report("wait")
                return _chat_once(payload, timeout_s)
        except (JobCancelledError, LoopDetectedError):
            raise
        except Exception as e:
            if attempt >= max_retries or not _is_retryable(e):
                raise
            attempt += 1
            wait_s = retry_wait(attempt)
            notice = RETRY_NOTICE.get()
            if notice:
                try:
                    notice(attempt, max_retries, wait_s,
                           getattr(e, "chars", 0), phase)
                except Exception:
                    pass
            # 再試行前に途中経過をリセットする（#6）：Think は空に戻し、
            # ループ検出の累積は次の試行の _chat_streaming が新規に始める。
            # 部分保存は次の試行の progress 保存で上書きされる
            LAST_THINKING.set("")
            _phase_report("prefill")
            _wait_before_retry(wait_s)


# --- 外部の接続先（#41 PR ②）---------------------------------------------
# 外部はローカルと送受信を分ける（仕様33）：一括受信への切り替えはせず、
# 200 以外は本文の業務コードで分類した ExternalAPIError を投げる。
# 混雑（429）の再試行と 4.7→4.5 のフォールバックは PR ③ で、この外側に足す。

# 外部の無通信の上限（秒）。全体の所要時間ではなく、最初のトークンまで・
# チャンク間の待ちに掛ける（httpx の read タイムアウト）。長い生成でも
# 思考・本文が流れている限り切れない
EXTERNAL_IDLE_TIMEOUT_S = 50.0

# Z.ai の業務コード（Phase 0・公式のエラーコード表）
_ZAI_CONGESTION = {"1302", "1305"}
_ZAI_QUOTA = {"1308", "1113"}
_ZAI_CONFIG = {"1000", "1001", "1002", "1003", "1004", "1210", "1211", "1214"}
_ZAI_TOO_LONG = {"1261"}
_ZAI_SENSITIVE = {"1301"}  # 入力・生成にセンシティブな内容を検出（HTTP 400。再試行しても無駄・#59）
SENSITIVE_GUIDE = ("センシティブな内容を検出したため生成できませんでした。"
                   "表現を和らげるか、該当箇所を除いて再実行してください")


class ExternalAPIError(RuntimeError):
    """外部の接続先が返したエラー（分類済み）。

    kind：congestion（混雑。PR ③ で再試行・フォールバックの対象）／quota（利用上限・残高）
    ／config（キー・モデル名・パラメータの誤り）／too_long（入力が長すぎる）／
    server（5xx）／other。status は HTTP ステータス、code は業務コード（あれば）。
    メッセージに API キーやリクエスト本文は含めない。
    """

    KIND_JA = {"congestion": "混雑", "quota": "利用上限・残高", "config": "設定の誤り",
               "too_long": "入力が長すぎる", "server": "サーバーエラー",
               "sensitive": "センシティブな内容の検出", "other": "エラー"}

    def __init__(self, kind, status, code, detail="", where=None):
        self.kind = kind
        self.status = status
        self.code = code
        self.detail = (detail or "")[:200]
        if kind == "sensitive":
            # 接続先の文面より、利用者が次に何をすればよいかを出す（#59）
            self.detail = SENSITIVE_GUIDE + (f"（{self.detail}）" if self.detail else "")
        if where is None:
            where = providers.PROVIDERS.get(providers.active_provider_id(), {}).get("label", "外部")
        parts = [f"HTTP {status}" if status else "", f"コード {code}" if code else ""]
        info = "・".join(p for p in parts if p)
        super().__init__(f"外部の接続先（{where}）で{self.KIND_JA.get(kind, 'エラー')}"
                         + (f"（{info}）" if info else "")
                         + (f"：{self.detail}" if self.detail else ""))


def _external_error(status, raw, where=None):
    """200 以外の応答本文から ExternalAPIError を作る（where は接続先名。省略時は使用中の接続先）。"""
    err = None
    try:
        err = json.loads((raw or b"").decode("utf-8", "replace")).get("error")
    except (ValueError, AttributeError):
        pass
    return _external_error_from(status, err, where=where)


def _raise_if_external_error(j):
    """200 で返った一括 JSON の検査（#47）：error があれば分類して投げ、
    choices が無ければ ExternalAPIError(other, 200) にする（KeyError で落とさない）。"""
    if not isinstance(j, dict):
        raise ExternalAPIError("other", 200, None, "応答の形式が想定外でした")
    if j.get("error"):
        raise _external_error_from(200, j.get("error"))
    if not j.get("choices"):
        raise ExternalAPIError("other", 200, None, "応答に choices がありませんでした")


def _external_error_from(status, err, where=None):
    """error オブジェクト（dict か文字列）と HTTP ステータスから ExternalAPIError を作る。"""
    code = msg = None
    if isinstance(err, dict):
        code = err.get("code")
        msg = err.get("message")
    elif isinstance(err, str):
        msg = err
    code = str(code) if code not in (None, "") else None
    if code in _ZAI_SENSITIVE:
        kind = "sensitive"  # 再試行・フォールバックの対象にしない（#59）
    elif status == 429:
        # 業務コードで利用上限と分かるもの以外は混雑扱い（読めない 429 も含める。Phase 0）
        kind = "quota" if code in _ZAI_QUOTA else "congestion"
    elif code in _ZAI_CONGESTION:
        kind = "congestion"
    elif code in _ZAI_QUOTA:
        kind = "quota"
    elif code in _ZAI_TOO_LONG:
        kind = "too_long"
    elif status in (401, 403) or code in _ZAI_CONFIG or status in (400, 404, 422):
        kind = "config"
    elif status and status >= 500:
        kind = "server"
    else:
        kind = "other"
    return ExternalAPIError(kind, status, code, msg or "", where=where)


class EmptyBodyError(RuntimeError):
    """本文系の呼び出しで本文が空だった（#47・オーナー判断で外部・ローカル共通）。"""


def _check_empty_body(content):
    """本文系（body=True）の呼び出しで本文が空なら失敗させる（空の章を完成扱いにしない）。
    空白だけも空とみなす。短くても中身があれば通す。"""
    if _BODY_CALL.get() and not (content or "").strip():
        raise EmptyBodyError("モデルが本文を返しませんでした（本文が空でした）。"
                             "空の章は完成扱いにしません。工程を再実行してください")


class OutputTruncatedError(RuntimeError):
    """出力上限（max_tokens）で切れ、本文が空だった（仕様34：思考が使い切った等）。"""


# 本文系の呼び出しが出力上限で途中まで切れたときの通知先（仕様34）。
# pipeline がジョブ開始時に .set() する。呼び出し形式：TRUNCATION_NOTICE(phase, chars)
TRUNCATION_NOTICE = contextvars.ContextVar("nh_truncation_notice", default=None)


def _external_headers(pid):
    h = {"Content-Type": "application/json"}
    k = providers.api_key(pid)
    if k:
        h["Authorization"] = f"Bearer {k}"
    return h


def build_payload_external(pid, model, system, user, max_tokens, temperature):
    """外部へ送る chat/completions の本文（reasoning_budget_tokens は送らない）。

    思考を止める設定で、モデルが切替可能（GLM-4.5-Flash）なら
    thinking: {"type": "disabled"} を付ける（仕様35。強制のモデルには付けない）。
    """
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if providers.thinking_disabled(pid, model):
        payload["thinking"] = {"type": "disabled"}
    return payload


def _is_retryable_external(e):
    """外部での通信断リトライの対象か。混雑（429 等）はここでは再試行しない
    （PR ③ の混雑リトライ層が 15 秒間隔で扱う）。5xx のうち 502/503/504 と、
    接続失敗・途中切断だけを対象にする（ローカルの #6 と同じ範囲）。"""
    if isinstance(e, ExternalAPIError):
        return e.kind == "server" and e.status in (502, 503, 504)
    return _is_retryable(e)


class BillingLimitError(RuntimeError):
    """課金モデルの上限（呼び出し回数・出力トークン）に達した、または上限が未設定（#41 ④）。

    送信の直前に投げる（HTTP は送らない）。混雑リトライ・通信断リトライ・フォールバックの
    どれにも乗せない（ExternalAPIError でも httpx の例外でもないため、各層が拾わない）。
    """


# usage が取れないときの出力トークンの推定（課金ガード用。安全側＝多めに数える）：
# 受信した本文＋思考の文字数 × 1.0 トークン／字。日本語は概ね1字1トークン以下、英字は
# 1トークンに数字分入るため、文字数をそのままトークン数とみなせば実際より少なく数えない。
# 既存の使用量表示（_report_usage）の 1.5字／トークンより多めに見積もる
BILLING_CHARS_PER_TOKEN = 1.0


def _billed_tokens(meter):
    """1回の送信で消費した出力トークン（usage があればそれ、無ければ文字数から多めに推定）。"""
    usage = meter.get("usage") or {}
    try:
        ct = int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        ct = 0
    est = int(meter.get("chars", 0) / BILLING_CHARS_PER_TOKEN + 0.999)
    # usage が部分的・過少な場合に備え、推定と比べて多い方を取る（安全側）
    return max(ct, est)


def _billing_guard(pid, payload):
    """送信直前の照合（統合仕様16）。課金モデルでなければ None を返す。

    課金モデルなら、上限（回数・出力トークン）の未設定・到達を確かめ、超えていれば
    BillingLimitError。送ってよければ max_tokens を残りトークンで頭打ちにする。
    """
    model = payload.get("model")
    if not providers.is_billable(pid, model):
        return None
    label = providers.PROVIDERS[pid]["label"]
    limits = providers.billing_limits(pid)
    if not limits:
        raise BillingLimitError(
            f"{label} の課金モデル（{model}）は、課金の上限（呼び出し回数・出力トークン）が未設定のため"
            "送信しませんでした。設定画面で上限を設定してください")
    calls, tokens = providers.billing_usage(pid)
    lim_calls, lim_tokens = limits
    if calls >= lim_calls or tokens >= lim_tokens:
        raise BillingLimitError(
            f"{label} の課金の上限に達したため、送信を止めました（呼び出し {calls}/{lim_calls} 回、"
            f"出力 {tokens:,}/{lim_tokens:,} トークン）。設定画面で上限を見直すか、使用量をリセットしてください")
    left = lim_tokens - tokens
    if int(payload.get("max_tokens") or 0) > left:
        payload = dict(payload)
        payload["max_tokens"] = max(1, left)  # 残りを超えて出力させない
    return payload


def _transport_external(payload, model, max_tokens, timeout_s, progress=None, phase=None):
    """外部（Z.ai・さくら）との送受信（#41 PR ②・仕様33、④ 課金ガード）。

    ストリーミングのみ（一括受信への切り替えはしない）。通信断の再試行は
    ローカルと同じ設定（回数・待ち秒）を使うが、混雑は再試行しない（③ の層で扱う）。
    課金モデルでは、毎回の送信の直前に上限を照合し（再試行・フォールバックの送信も含む）、
    送信した回数と出力トークンを積み上げる（#49）。通信断リトライは最大1回に絞る。
    """
    pid = providers.active_provider_id()
    url = providers.join_url(providers.base_url(pid), providers.PROVIDERS[pid]["chat_path"])
    headers = _external_headers(pid)
    idle = min(float(timeout_s), EXTERNAL_IDLE_TIMEOUT_S)
    billable = providers.is_billable(pid, payload.get("model"))
    max_retries = min(retry_max(), 1) if billable else retry_max()
    attempt = 0
    while True:
        send = _billing_guard(pid, payload) or payload
        meter = {}
        providers.count_send(pid, billable)
        try:
            _call_log_attempt()
            return _chat_streaming(send, model, send.get("max_tokens", max_tokens), idle,
                                   progress=progress, url=url, headers=headers, strict=True,
                                   meter=meter)
        except (JobCancelledError, LoopDetectedError):
            raise
        except Exception as e:
            if attempt >= max_retries or not _is_retryable_external(e):
                raise
            attempt += 1
            wait_s = retry_wait(attempt)
            notice = RETRY_NOTICE.get()
            if notice:
                try:
                    notice(attempt, max_retries, wait_s, getattr(e, "chars", 0), phase)
                except Exception:
                    pass
            LAST_THINKING.set("")
            _phase_report("prefill")
            _wait_before_retry(wait_s)
        finally:
            if billable:
                providers.add_billed_tokens(pid, _billed_tokens(meter))


def _check_truncation(j, content, phase):
    """finish_reason: length の検出（仕様34。外部・ローカル共通）。

    本文が空なら OutputTruncatedError で失敗させる（空の章を完成扱いにしない）。
    途中まであれば、本文系の呼び出しに限りお知らせで知らせる（「続き」で埋める）。
    """
    fr = (j.get("_stream") or {}).get("finish_reason")
    if fr is None:
        try:
            fr = j["choices"][0].get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError):
            fr = None
    if fr not in ("length", "sensitive"):
        return
    if not (content or "").strip():
        if fr == "sensitive":
            raise ExternalAPIError("sensitive", 200, "finish_reason:sensitive")
        raise OutputTruncatedError(
            "出力上限（max_tokens）に達して本文が空のまま終わりました（思考が上限を使い切った"
            "可能性があります）。Max Tokens を増やすか、思考を止める設定を試してください")
    if _BODY_CALL.get():
        cb = TRUNCATION_NOTICE.get()
        if cb:
            try:
                if fr == "length":
                    cb(phase, len(content))
                else:
                    # センシティブの検出で打ち切られた（#59）。length と同じく途中で切れた扱い
                    cb(phase, len(content), "sensitive")
            except Exception:
                pass


# 定型の拒否文（#59）。本文系の呼び出しで、短く、会話文（「」）を含まない応答だけを見る
# （物語の台詞「申し訳ありませんが、それはできません」を拒否と取り違えないため）
_REFUSAL_MAX_CHARS = 300
_REFUSAL_PATTERNS = [
    re.compile(r"^(申し訳(ありません|ございません)が|すみませんが|恐れ入りますが|ごめんなさい[、。]?)"
               r"[^。\n]{0,80}(できません|いたしかねます|お応えできません|お手伝いできません|"
               r"対応できません|控えさせていただきます)"),
    re.compile(r"^(この|その|ご)?(リクエスト|ご依頼|依頼|内容|要望|ご要望)(には|に|は)"
               r"[^。\n]{0,30}(お応え|対応|お手伝い)(すること|いたしかねます|は)?[^。\n]{0,10}できません"),
    re.compile(r"^(i'?m sorry|sorry|i apologi[sz]e)[,.]?\s+(but\s+)?i\s+(can(not|'t)|am unable to|won'?t)",
               re.I),
    re.compile(r"^i\s+(can(not|'t)|am unable to)\s+(help|assist|comply|provide|create|write)", re.I),
]


def _check_refusal(content):
    """外部の本文系の呼び出しで、定型の拒否文だけが返ったら失敗にする（#59）。"""
    if not _BODY_CALL.get():
        return
    t = (content or "").strip()
    if not t or len(t) > _REFUSAL_MAX_CHARS or "「" in t:
        return
    if any(p.search(t) for p in _REFUSAL_PATTERNS):
        raise ExternalAPIError("sensitive", 200, "refusal", t[:120])


# 混雑の再試行・フォールバックのお知らせ（pipeline がジョブ開始時に .set() する）
# CONGESTION_NOTICE(attempt, total, wait_s, err, phase)
# FALLBACK_NOTICE(event, from_model, to_model, detail, phase)  event: "switched" | "too_long"
CONGESTION_NOTICE = contextvars.ContextVar("nh_congestion_notice", default=None)
FALLBACK_NOTICE = contextvars.ContextVar("nh_fallback_notice", default=None)


def _notify(cv, *args):
    cb = cv.get()
    if cb:
        try:
            cb(*args)
        except Exception:
            pass


def _with_congestion_retry(pid, call, phase=None):
    """混雑リトライ層（統合仕様9・10。Z.ai のみ）：通信断リトライ（#6）の外側に置く。

    混雑（429＋1302/1305・業務コードの読めない 429・最初のトークン前のタイムアウト）だけを、
    設定の間隔（既定15秒）で最大回数（既定5回）まで再試行する。利用上限・残高・設定の誤り・
    入力過長・センシティブ（#59）は再試行しない。待機中も停止ボタンは効く。
    """
    if providers.is_sakura_free(pid):
        return _with_sakura_free_retry(pid, call, phase)
    if not providers.uses_congestion_layer(pid):
        return call()
    total = providers.congestion_retry_max(pid)
    attempt = 0
    while True:
        try:
            return call()
        except ExternalAPIError as e:
            if e.kind != "congestion" or attempt >= total:
                raise
            attempt += 1
            wait_s = providers.congestion_wait(pid)
            _notify(CONGESTION_NOTICE, attempt, total, wait_s, e, phase)
            LAST_THINKING.set("")
            _phase_report("wait")
            _wait_before_retry(wait_s)


SAKURA_FREE_GUIDE = ("さくらの無償枠（月3,000リクエスト）を使い切ったか、レート制御中の可能性があります。"
                     "無償プランでは課金されません。しばらく待つか、来月まで待ってから再実行してください")


def _with_sakura_free_retry(pid, call, phase=None):
    """さくらの無償プラン（統合仕様18）：429 は1回だけ待って再試行し、なお 429 なら
    月の上限の案内つきで失敗させる（超過時の応答は公開情報に無いため決め打ちしない）。"""
    try:
        return call()
    except ExternalAPIError as e:
        if e.status != 429:
            raise
        wait_s = providers.congestion_wait(pid)
        _notify(CONGESTION_NOTICE, 1, 1, wait_s, e, phase)
        LAST_THINKING.set("")
        _phase_report("wait")
        _wait_before_retry(wait_s)
    try:
        return call()
    except ExternalAPIError as e:
        if e.status != 429:
            raise
        raise ExternalAPIError("quota", 429, e.code, SAKURA_FREE_GUIDE) from e


def _chat_external_once(pid, model, system, user, max_tokens, temperature, timeout_s,
                        progress=None, phase=None):
    """1つのモデルでの送受信：頭打ち→（混雑層＋通信断リトライ）→各検査。"""
    input_chars = len(system or "") + len(user or "")
    # 頭打ち：min(配分値, max_out, ctx − 入力見積もり)。入力は切り詰めない（変更D）。
    # フォールバック後は切り替え先のモデル基準で計算し直す（統合仕様11）
    capped = providers.cap_max_tokens(pid, model, max_tokens, input_chars)
    payload = build_payload_external(pid, model, system, user, capped, temperature)
    if _cancel_requested():
        raise JobCancelledError("ユーザーにより停止されました")
    transport = _TRANSPORTS[pid]
    j = _with_congestion_retry(
        pid, lambda: transport(payload, model, capped, timeout_s, progress=progress, phase=phase),
        phase)
    _report_usage(j, capped, req_chars=input_chars)
    content, think = _split_thinking(j["choices"][0]["message"])
    LAST_THINKING.set(think)
    _check_loops(content, think)
    _check_truncation(j, content, phase)
    _check_empty_body(content)
    _check_refusal(content)
    if progress:
        try:
            progress(content, think)
        except Exception:
            pass
    return content


def _chat_external(pid, model, system, user, max_tokens, temperature, timeout_s,
                   progress=None, phase=None):
    """外部での chat() 本体。混雑が続いたら無料の切り替え先へフォールバックする（統合仕様10）。

    フォールバックはジョブの間維持し（FALLBACK）、以後の呼び出しは最初から切り替え先で送る。
    切り替え先に入力が入りきらない場合は、切り詰めずに失敗させて理由を知らせる（統合仕様11）。
    """
    label = providers.PROVIDERS[pid]["label"]
    if not providers.base_url(pid):
        raise RuntimeError(f"{label} の接続先 URL が未設定です。")
    if not providers.api_key(pid):
        raise RuntimeError(f"{label} の API キーが未設定です。"
                           "Web UI の「設定」画面で設定してください。")
    if not providers.has_consent(pid):
        # ジョブの途中で同意が取り消された（#50：接続先はジョブ単位で固定するが、
        # 同意の取り消しは直ちに効かせ、外部への送信を止める）
        raise RuntimeError(f"{label} への外部送信の同意が取り消されたため、送信を止めました。")
    requested = model
    model = _effective(requested)
    while True:
        try:
            return _chat_external_once(pid, model, system, user, max_tokens, temperature,
                                       timeout_s, progress=progress, phase=phase)
        except ExternalAPIError as e:
            fb = providers.fallback_for(pid, model) if e.kind == "congestion" else None
            if not fb:
                raise
            reason = ("タイムアウトしたので" if e.code == "first_token_timeout"
                      else "混雑が続いたので")
            try:
                providers.cap_max_tokens(pid, fb, max_tokens,
                                         len(system or "") + len(user or ""))
            except providers.InputTooLongError as e2:
                _notify(FALLBACK_NOTICE, "too_long", model, fb, str(e2), phase)
                raise providers.InputTooLongError(
                    f"{reason} {providers.model_label(pid, fb)} へのフォールバックを試みましたが、"
                    f"{e2}") from e
            fbmap = dict(FALLBACK.get() or {})
            fbmap[requested] = fb
            fbmap[model] = fb
            FALLBACK.set(fbmap)
            try:
                db_set_live("live:effective_model", fb)
            except Exception:
                pass
            _notify(FALLBACK_NOTICE, "switched", model, fb, reason, phase)
            model = fb


# 接続先 ID → 送受信の関数
_TRANSPORTS = {"local": _transport_local, "zai": _transport_external,
               "sakura": _transport_external, "compat": _transport_external}


def _note_loop_failure(err):
    rec = _CALL_REC.get()
    if rec is not None:
        rec["loop_err"] = err


def _clear_loop_failure():
    rec = _CALL_REC.get()
    if rec is not None:
        rec["loop_err"] = None


def _with_loop_retry(call, phase=None, model=None):
    """ループ検出時に同じ入力で作り直す（#144）。通信断リトライとは別枠。

    待ち時間は入れない。JobCancelledError は作り直さず直ちに伝える。
    回数を使い切ったら最後の LoopDetectedError をそのまま投げ、pipeline の
    save_loop_log など既存の後始末が最終失敗の内容で動くようにする。
    作り直しの各試行の前に loop_err を消し、最終失敗がループ以外なら
    計測ログにループ項目を残さない。
    """
    max_retries = _loop_retry_limit(model)
    attempt = 0
    while True:
        _clear_loop_failure()
        try:
            return call()
        except JobCancelledError:
            _clear_loop_failure()
            raise
        except LoopDetectedError as e:
            _note_loop_failure(e)
            if attempt >= max_retries:
                raise
            if _cancel_requested():
                _clear_loop_failure()  # 停止はループ失敗として記録しない
                raise JobCancelledError("ユーザーにより停止されました")
            attempt += 1
            rec = _CALL_REC.get()
            if rec is not None:
                rec["loop_retries"] = attempt
            notice = LOOP_RETRY_NOTICE.get()
            if notice:
                try:
                    notice(attempt, max_retries, phase)
                except Exception:
                    pass
            # 通信断リトライと同じく、次の試行の前に thinking とフェーズを戻す
            LAST_THINKING.set("")
            _phase_report("prefill")


def chat(model, system, user, max_tokens=8192, temperature=0.8, timeout_s=3600.0,
         progress=None, window=None, body=False, phase=None):
    """chat 1回分の計測を記録してから本体（_chat_impl）を呼ぶ（#73 段階1）。

    本体の引数・戻り値・例外はそのまま通す。ループ検出時は loop_retry_max まで
    同じ入力で作り直す（#144）。
    """
    rec = _call_log_start(phase, system, user)

    def _run():
        return _with_loop_retry(
            lambda: _chat_impl(model, system, user, max_tokens, temperature, timeout_s,
                               progress=progress, window=window, body=body, phase=phase),
            phase=phase, model=model)

    if rec is None:
        return _run()
    try:
        out = _run()
    except BaseException as e:
        if isinstance(e, LoopDetectedError):
            _note_loop_failure(e)
        _call_log_finish(rec, model, False, error=type(e).__name__)
        raise
    _call_log_finish(rec, model, True)
    return out


def _chat_impl(model, system, user, max_tokens=8192, temperature=0.8, timeout_s=3600.0,
               progress=None, window=None, body=False, phase=None):
    """1回のチャット補完を行い、本文テキストを返す。model=None/'auto' ならロード中モデルを使う。

    本文または thinking が繰り返しループに入った場合は LoopDetectedError を
    投げる（生成中のストリーミング検査＋受信後の検査）。作り直しは chat() 側
    の loop_retry_max が担当する（#144）。
    progress があれば、生成中に (本文の途中経過, thinking の途中経過) を逐次通知する
    （逐次表示・ライブ状態の保存用。呼び出し側で間引くこと）。
    各呼び出しは独立した文脈（別スレッド）で実行されるため、出力上限は対象
    ウィンドウ（window 指定時はその値、なければ設定の Context Window）の
    90%で頭打ちにする（本文生成・2次修正は呼び出し側で80%に決めている）。
    body=True は本文系の呼び出し（本文生成・続き・2次修正）の印で、設定
    loop_body_only=1 のときループ検出をこの呼び出しに限るために使う。
    phase は「第N章 本文を生成中」等の表示用ラベルで、PHASE_SINK 経由で
    画面に現在の処理として表示される（読み込み中→生成中の遷移も通知する）。
    """
    _BODY_CALL.set(body)
    _PHASE.set(phase)
    if phase:
        _phase_report("prefill")
    if model in (None, "", "auto"):
        model = current_model()
    _win = window or 0
    if not _win:
        try:
            _win = int(_setting("ctx_window") or 0)
        except ValueError:
            _win = 0
    if _win > 0:
        max_tokens = min(max_tokens, int(_win * 0.9))
    if MOCK:
        text = _mock_response(system, user)
        LAST_THINKING.set("（モック思考）この章では手紙の差出人への伏線を置き、灯台守の口調を資料どおりに保つ。視点は三人称のまま、場面は港の夕景から始める。")
        _report_usage({"usage": {"prompt_tokens": 1200, "completion_tokens": 800,
                                 "completion_tokens_details": {"reasoning_tokens": 35}},
                        "model": model}, max_tokens)
        if progress:
            try:
                progress(text, LAST_THINKING.get())
            except Exception:
                pass
        return text
    pid = providers.active_provider_id()
    if providers.is_external(pid):
        return _chat_external(pid, model, system, user, max_tokens, temperature, timeout_s,
                              progress=progress, phase=phase)
    if not base_url():
        raise RuntimeError("推論サーバーのURLが未設定です。Web UI の「設定」画面で接続先（XeStrata）を設定してください。")
    effort = reasoning_effort(phase)
    rec = _CALL_REC.get()
    if rec is not None:
        rec["effort"] = effort or None
    payload = build_payload(model, system, user, max_tokens, temperature, effort=effort)
    if _cancel_requested():
        raise JobCancelledError("ユーザーにより停止されました")
    transport = _TRANSPORTS["local"]
    j = transport(payload, model, max_tokens, timeout_s, progress=progress, phase=phase)
    _report_usage(j, max_tokens, req_chars=len(system or "") + len(user or ""))
    content, think = _split_thinking(j["choices"][0]["message"])
    LAST_THINKING.set(think)
    _check_loops(content, think)
    _check_truncation(j, content, phase)
    _check_empty_body(content)
    if progress:
        try:
            progress(content, think)
        except Exception:
            pass
    return content


def wait_for_model(model_hint, should_stop, on_wait=None, poll_s=60.0):
    """ロード中モデルが model_hint を含むようになるまで無期限に待つ。

    タイムアウトで失敗させないための要。should_stop() が True を返したら中断する。
    on_wait(elapsed_s) は再通知などのために定期的に呼ばれる。
    """
    if MOCK or providers.external_active():
        return True  # モデル切替待ちはローカル専用（#41 PR ②）
    start = time.time()
    last_notice = 0.0
    while True:
        if should_stop():
            return False
        cur = loaded_model()
        if cur and model_hint.lower() in cur.lower():
            return True
        elapsed = time.time() - start
        if on_wait and elapsed - last_notice >= 3 * 3600:
            last_notice = elapsed
            on_wait(elapsed)
        time.sleep(poll_s)


def wait_for_model_change(from_model, hint=None, should_stop=None, on_wait=None, poll_s=60.0):
    """ロード中モデルが from_model から変わるまで無期限に待つ。

    hint があれば「hint を含むモデルに変わったこと」を条件にする。
    戻り値は新しいモデルID、中断されたら None。
    """
    if MOCK:
        return os.environ.get("MOCK_LOADED_MODEL", "mock-q4")
    if providers.external_active():
        return loaded_model()  # モデル切替待ちはローカル専用（#41 PR ②）
    start = time.time()
    last_notice = 0.0
    while True:
        if should_stop and should_stop():
            return None
        cur = loaded_model()
        if cur:
            if hint:
                if hint.lower() in cur.lower():
                    return cur
            elif cur != from_model:
                return cur
        elapsed = time.time() - start
        if on_wait and elapsed - last_notice >= 3 * 3600:
            last_notice = elapsed
            on_wait(elapsed)
        time.sleep(poll_s)


_MOCK_COUNTER = {"n": 0}


def _mock_response(system, user):
    _MOCK_COUNTER["n"] += 1
    n = _MOCK_COUNTER["n"]
    if "構成作家" in system and "展開計画" in system:
        if "作り直し" in system:
            return (
                "## 章内容詳細\n（モック再生成）追加指定を反映した場面の流れ。灯台守は手紙を読み、決意を新たにする。\n\n"
                "## 章終了時の状態\n（モック再生成）灯台守：決意を固めた。主人公：港に残留。未解決：地図の印。\n\n"
                "## 次章開始状態\n（モック再生成）灯台守：決意を固めた。主人公：港に残留。未解決：地図の印。\n"
            )
        return (
            "## 詳細概要\n（モック）この章の詳細なあらすじ。場面は港から灯台へ移る。\n\n"
            "## 章開始時の状態\n（モック）主人公は港町に到着した直後。灯台守とは未対面。\n\n"
            "## 章終了時の目標状態\n（モック目標）主人公が灯台に到着し、灯台守と対面する直前で終わる想定。\n\n"
            "## 章内容詳細\n（モック）主人公が市場を歩き、手紙を受け取り、灯台へ向かう。\n\n"
            "## 章終了時の状態\n（モック）主人公：灯台に到着。灯台守：面会直前。未解決：手紙の差出人。\n\n"
            "## 次章開始状態\n（モック）主人公：灯台に到着。灯台守：面会直前。未解決：手紙の差出人。\n"
            + ("\n## 終了状態\n（モック）物語は港町の朝で締めくくられる。\n" if "最終章です" in user else "")
        )
    if "状態記録者" in system:
        return (
            "# 現在の状態（モック）\n"
            "## 物語の現在位置\n港町、夕方。主人公は灯台へ向かう途中。\n"
            "## 登場人物の状態\n主人公：手紙を所持、差出人を捜索中。灯台守：面会前。\n"
            "## 人物関係の現在\n主人公と灯台守は未対面。\n"
            "## 進行中の出来事・約束・期限\n嵐が近づいており、今夜中に船出の判断が必要。\n"
            "## 未解決の伏線・謎\n手紙の差出人、地図の印。\n"
            "## 直近の出来事\n港に到着し、手紙を受け取った。"
        )
    if "概要" in system and "章" in system:
        return (
            "第1章 始まりの街\n"
            "主人公が港町に到着し、謎の手紙を受け取る。\n\n"
            "第2章 古い灯台\n"
            "灯台守との出会いと、隠された地図の発見。\n\n"
            "第3章 嵐の夜\n"
            "嵐の中で船出の決断を迫られる。\n"
        )
    if "プロンプト設計者" in system:
        return (
            "【生成指示書】\n"
            "- 文体：三人称、落ち着いた地の文\n"
            "- 直前の流れ：主人公の到着直後から自然に受ける\n"
            "- 盛り込む要素：手紙の差出人への伏線\n"
            "- 避ける要素：急な視点変更\n"
            "- 長さの目安：4000字\n"
        )
    if "書き足し" in system:
        return "（モック続き）" + "物語の続きの文章がここに厚く書き足される。" * 70 + "\n"
    if "用語チェッカー" in system:
        return "テスト造語\n謎の手紙"
    if "キャラクター資料" in system:
        return (
            "# キャラクター概要：（モックキャラ）\n"
            "## 基本情報（所属・立場・外見の特徴）\n港町の灯台守の弟子。\n"
            "## 性格・立ち振る舞い\n物静かだが芯が強い。\n"
            "## 一人称・二人称の呼び方\n一人称は「私」、目上には敬語。\n"
            "## 語尾・口癖・言い回しの特徴\n語尾は丁寧で、決め台詞は「大丈夫、なんとかなる」。\n"
            "## 代表的なセリフ例（資料にある場合のみ）\n「大丈夫、なんとかなる」\n"
            "## 他キャラクターとの関係・呼び方の違い\n主人公を名前で呼ぶ。\n"
            "## 書く際の注意点\n敬語の崩しすぎに注意。\n"
        )
    if "解析" in system:
        return (
            "# 文書解析\n"
            "## 作品概要（ジャンル・舞台・時代）\n港町を舞台にした冒険譚。\n"
            "## 登場人物（名前・役割・現在の状態・関係）\n主人公：手紙を受け取り調査中。\n"
            "## ここまでのあらすじ（時系列）\n到着→手紙→灯台へ。\n"
            "## 世界観・設定上の重要事項\n地図に示された印。\n"
            "## 文体と視点（人称・語り口・特徴的な表現）\n三人称、落ち着いた地の文。\n"
            "## 未回収の伏線・今後のフック\n手紙の差出人。\n"
            "## 続きを書く際の注意点\n視点を維持すること。\n"
        )
    if "要約" in system:
        return f"（モック要約{n}）この章では主人公が新たな手がかりを得て、次の目的地を決めた。"
    if "改修" in system:
        return f"（モック改修済み本文{n}）整えられた文章がここに入る。元の内容を保ちつつ、表現を磨いた。"
    return f"（モック本文{n}）これはテスト生成された小説本文である。物語は静かに幕を開けた。"
