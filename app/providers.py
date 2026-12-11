"""推論の接続先（プロバイダ）とモデルのカタログ（#41）。

PR ② から外部（Z.ai・さくらの AI Engine）を設定 `llm_provider` で選べる。
既定はローカル（XeStrata）のまま。外部は、設定画面で外部送信への同意を
保存したときだけ有効になる（同意の無い外部指定はローカル扱い）。

設定キー（外部のみ。ローカルは従来の strata_base_url／strata_api_key を流用）：
- prov:<id>:base_url／api_key／model／revise_model（2次修正用モデル。空なら model）
- prov:<id>:consent（"1"＝外部送信に同意済み）
- prov:zai:thinking（"0"＝切替可能なモデルで思考を止める。既定は止めない）
- prov:sakura:plan（"free"＝無償プラン／"paid"＝従量課金。既定は安全側の paid）

数値の出典（2026-12-02 時点）：
- URL・思考の返し方・出力上限：#41 の Phase 0（実キーでの確認、Muse）
- 料金：Z.ai 公式の料金ページ（https://docs.z.ai/guides/overview/pricing）
  の 2026-12-02 23:19 時点の写し（オーナー確認）。無料のテキストモデルは
  GLM-4.7-Flash と GLM-4.5-Flash の2つだけ。カタログに無いモデル名は、
  常に「課金の可能性あり」として扱う（統合仕様3）
"""
import contextvars
import json
import time


# 料金を確認した日（料金改定に気づけるよう、画面の警告に添えて出す）
PRICING_CHECKED_ON = "2026-12-02"

PROVIDERS = {
    "local": {
        "label": "ローカル LLM（XeStrata）",
        "external": False,
        # ローカルは設定画面の接続先 URL（strata_base_url）を使う
        "base_url": None,
        "chat_path": "/v1/chat/completions",
        "models_path": "/v1/models",
        "slots_path": "/slots",
        "selectable": True,
    },
    "zai": {
        "label": "Z.ai",
        "external": True,
        "base_url": "https://api.z.ai/api/paas/v4",
        "chat_path": "/chat/completions",
        "models_path": "/models",  # モデル一覧の自動取得に使う（課金されない GET）
        "slots_path": None,
        "error_style": "zai",  # 429 等の本文に業務コード（error.code）を持つ
        "selectable": True,
    },
    "sakura": {
        "label": "さくらの AI Engine",
        "external": True,
        "base_url": "https://api.ai.sakura.ad.jp/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",  # 接続テストに使える（無償枠を消費しない）
        "slots_path": None,
        "error_style": "openai",
        "selectable": True,
    },
    # 任意の OpenAI 互換 API（OpenRouter・OpenAI・自前の vLLM など）。料金表を持たないため、
    # 例外なく「無料・有料の判定なし」「課金ガード（上限）なし」（オーナー判断）。
    # 料金は利用者が接続先で確かめる。URL は利用者が入れる（既定なし）
    "compat": {
        "label": "その他の OpenAI 互換 API",
        "external": True,
        "base_url": "",
        "chat_path": "/chat/completions",
        "models_path": "/models",
        "slots_path": None,
        "error_style": "openai",
        "selectable": True,
    },
}

# OpenAI 互換 API としてまとめて見せる接続先（Z.ai・さくらはプリセット。#41 の専用処理は ID で効く）
OPENAI_COMPAT_IDS = ("zai", "sakura", "compat")

# ctx：文脈長（トークン）／max_out：max_tokens の合法な上限（Phase 0 の実測。
# 範囲外は HTTP 400／業務コード 1210）。思考トークンも max_out に含まれる。
# thinking："forced"＝止められない、"switchable"＝{"type": "disabled"} で止められる。
# price：100万トークンあたりの米ドル（入力, 出力）。無料は (0, 0)。
MODELS = {
    "zai": [
        {"id": "glm-4.7-flash", "label": "GLM-4.7-Flash", "free": True, "price": (0, 0),
         "ctx": 200_000, "max_out": 131_072, "thinking": "forced",
         "fallback": "glm-4.5-flash"},
        {"id": "glm-4.5-flash", "label": "GLM-4.5-Flash", "free": True, "price": (0, 0),
         "ctx": 128_000, "max_out": 98_304, "thinking": "switchable"},
        {"id": "glm-5.3-flash", "label": "GLM-5.3-Flash", "free": False, "price": (0.15, 0.50),
         "ctx": None, "max_out": None, "thinking": "forced"},
        {"id": "glm-5.3-flashx", "label": "GLM-5.3-FlashX", "free": False, "price": (0.37, 1.25),
         "ctx": None, "max_out": None, "thinking": "forced"},
        {"id": "glm-5.4", "label": "GLM-5.4", "free": False, "price": (1.4, 4.4),
         "ctx": None, "max_out": None, "thinking": "forced"},
        {"id": "glm-5.3", "label": "GLM-5.3", "free": False, "price": (1.4, 4.4),
         "ctx": None, "max_out": None, "thinking": "forced"},
    ],
    # さくらの「（無料）」はモデルではなく契約プランで決まる（統合仕様18）。
    # quota=True は月3,000リクエストの無償枠の対象（クローズドモデルは対象外）
    "sakura": [
        {"id": "gpt-oss-120b", "label": "gpt-oss-120b", "quota": True,
         "ctx": None, "max_out": None, "thinking": "forced"},
    ],
    "compat": [],  # カタログなし：取得した一覧か手入力。無料・有料の判定はしない
}


def _setting(key, default=""):
    try:
        import db
        return db.get_setting(key, default)
    except Exception:
        return default


def pkey(pid, name):
    """接続先ごとの設定キー（prov:<id>:<name>）。"""
    return f"prov:{pid}:{name}"


def is_external(pid):
    return bool(PROVIDERS.get(pid, {}).get("external"))


def has_consent(pid):
    return _setting(pkey(pid, "consent")) == "1"


# ジョブ単位の固定（#50）：ワーカーがジョブを取り出した直後に、接続先・モデル・
# 2次修正用モデルを控える。ジョブの間はこれを使い、設定画面での切り替えは次のジョブから効く。
# ワーカーのスレッドだけで set する（画面のスレッドは常に設定を読む）
_PIN = contextvars.ContextVar("nh_provider_pin", default=None)


def pin_for_job():
    """今の設定で接続先とモデルを固定する（ワーカーがジョブ開始時に呼ぶ）。"""
    _PIN.set(None)
    pid = active_provider_id()
    pin = {"pid": pid}
    if is_external(pid):
        pin["model"] = model(pid)
        pin["revise_model"] = revise_model(pid)
    _PIN.set(pin)
    return pin


def unpin():
    _PIN.set(None)


def pinned():
    return _PIN.get()


def active_provider_id():
    """いま使う接続先の ID（設定 `llm_provider`、既定 local）。

    ジョブの実行中はジョブ開始時に固定した接続先を返す（#50）。
    未知の ID・選べない接続先・外部送信への同意が無い外部は、いずれも
    ローカル扱いにする（同意なしに外部へ送らないための最後の関所）。
    ジョブの途中で同意が取り消された場合は、llm 側で送信を止める。
    """
    pin = _PIN.get()
    if pin:
        return pin["pid"]
    pid = _setting("llm_provider", "local") or "local"
    spec = PROVIDERS.get(pid)
    if not spec or not spec.get("selectable"):
        return "local"
    if spec.get("external") and not has_consent(pid):
        return "local"
    if spec.get("external") and not base_url(pid):
        return "local"  # URL の無い「その他の OpenAI 互換 API」へは送らない
    return pid


def external_active():
    return is_external(active_provider_id())


def provider_spec(pid=None):
    """接続先の定義を返す（未知の ID はローカル扱い）。"""
    return PROVIDERS.get(pid or active_provider_id(), PROVIDERS["local"])


def join_url(base, path):
    """ベース URL とパスをつなぐ（ベース側の末尾の / は1つにまとめる）。"""
    return (base or "").rstrip("/") + (path or "")


def find_model(pid, model_id):
    """カタログからモデルの定義を探す。無ければ None（手入力のモデル名）。"""
    for m in MODELS.get(pid, []):
        if m["id"] == model_id:
            return m
    return None


def base_url(pid):
    """外部の接続先 URL（設定が空なら定義の既定値）。ローカルは llm.base_url() を使う。"""
    return (_setting(pkey(pid, "base_url")) or PROVIDERS[pid].get("base_url") or "").rstrip("/")


def api_key(pid):
    return _setting(pkey(pid, "api_key"))


def default_model(pid):
    """未設定時のモデル：カタログの先頭の無料モデル（無ければ先頭）。"""
    models = MODELS.get(pid, [])
    for m in models:
        if is_free(pid, m["id"]):
            return m["id"]
    return models[0]["id"] if models else ""


def model(pid):
    pin = _PIN.get()
    if pin and pin.get("pid") == pid and pin.get("model"):
        return pin["model"]  # ジョブの間は開始時のモデル（#50）
    return _setting(pkey(pid, "model")) or default_model(pid)


def revise_model(pid):
    """2次修正用モデル（空なら通常のモデルと同じ）。"""
    pin = _PIN.get()
    if pin and pin.get("pid") == pid and pin.get("revise_model"):
        return pin["revise_model"]
    return _setting(pkey(pid, "revise_model")) or model(pid)


# --- モデル一覧の自動取得 -------------------------------------------------
# 外部の接続先の GET <base_url>/models を呼び、取得したモデル ID を設定に控える。
# 呼ぶのは「API キーを保存したとき」「設定画面を開いて控えが古いとき（裏で）」
# 「接続テスト」「一覧の更新ボタン」。/models は生成ではないので課金・無償枠を消費しない。
# Z.ai・さくらでは、取得したモデルでもカタログに無いものは、従来の手入力と同じく
# 「課金の可能性あり」扱い（is_free は False のまま）。料金の安全側の判定は変えない。
#   prov:<id>:models_cache       … 取得したモデル ID の JSON 配列
#   prov:<id>:models_fetched_at  … 最後に取得できた時刻（UNIX 秒）
#   prov:<id>:models_error       … 最後の取得の失敗理由（成功で空に戻す）

MODELS_TTL = 24 * 3600  # 設定画面を開いたときに取り直す間隔
MODELS_MAX = 200        # 控える件数の上限（異常な応答で設定表を膨らませない）


def fetched_models(pid):
    """最後に取得できたモデル ID の一覧（無ければ空）。"""
    try:
        data = json.loads(_setting(pkey(pid, "models_cache")) or "[]")
    except ValueError:
        return []
    return [m for m in data if isinstance(m, str)] if isinstance(data, list) else []


def models_fetched_at(pid):
    try:
        return int(_setting(pkey(pid, "models_fetched_at")) or 0)
    except ValueError:
        return 0


def models_stale(pid, now=None):
    return (now or time.time()) - models_fetched_at(pid) >= MODELS_TTL


def _clean_model_id(raw):
    s = "".join(ch for ch in str(raw or "").strip() if ch.isprintable())
    return s[:100]


def parse_models_response(payload):
    """OpenAI 互換の /models の応答（{"data": [{"id": ...}, ...]}）からモデル ID を取り出す。"""
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError("モデル一覧の形式が想定と違います")
    out = []
    for it in items:
        mid = _clean_model_id(it.get("id") if isinstance(it, dict) else it)
        if mid and mid not in out:
            out.append(mid)
        if len(out) >= MODELS_MAX:
            break
    return out


def store_models(pid, ids):
    import db
    db.set_setting(pkey(pid, "models_cache"), json.dumps(list(ids), ensure_ascii=False))
    db.set_setting(pkey(pid, "models_fetched_at"), str(int(time.time())))
    db.set_setting(pkey(pid, "models_error"), "")


def clear_models(pid):
    """接続先 URL・キーが変わったときに古い控えを捨てる。"""
    import db
    for k in ("models_cache", "models_fetched_at", "models_error"):
        db.set_setting(pkey(pid, k), "")


def refresh_models(pid, timeout=10):
    """外部の /models を取得して控える。戻り値 (成功か, 表示文)。API キーは表示しない。"""
    import os
    import httpx
    import db
    if os.environ.get("MOCK_LLM", "0") == "1":
        return False, "モックモードのため、モデル一覧は取得しません。"
    spec = PROVIDERS.get(pid) or {}
    if not spec.get("external") or not spec.get("models_path"):
        return False, "この接続先はモデル一覧の取得に対応していません。"
    key = api_key(pid)
    if not key:
        return False, "API キーが未設定のため、モデル一覧を取得できません。"
    if not base_url(pid):
        return False, "接続先 URL が未設定のため、モデル一覧を取得できません。"
    try:
        r = httpx.get(join_url(base_url(pid), spec["models_path"]), timeout=timeout,
                      headers={"Authorization": f"Bearer {key}"})
        if r.status_code != 200:
            msg = f"モデル一覧を取得できませんでした（HTTP {r.status_code}）。"
        else:
            ids = parse_models_response(r.json())
            if not ids:
                msg = "モデル一覧が空でした。"
            else:
                store_models(pid, ids)
                return True, f"モデル一覧を取得しました（{len(ids)} 件）。"
    except (httpx.HTTPError, ValueError) as e:
        msg = f"モデル一覧を取得できませんでした（{type(e).__name__}）。"
    db.set_setting(pkey(pid, "models_error"), msg)
    return False, msg


def model_choices(pid):
    """設定画面のモデルの選択肢：カタログ＋取得した一覧のうちカタログに無いもの。"""
    ids = [m["id"] for m in MODELS.get(pid, [])]
    return ids + [m for m in fetched_models(pid) if m not in ids]


def fallback_for(pid, model_id):
    """混雑が続いたときの切り替え先（カタログの fallback。GLM-4.7-Flash → GLM-4.5-Flash）。

    切り替え先も無料のときだけ返す（黙って課金モデルへ移らない）。無ければ None。
    """
    m = find_model(pid, model_id)
    fb = m.get("fallback") if m else None
    if fb and fb != model_id and is_free(pid, fb):
        return fb
    return None


def congestion_retry_max(pid):
    """混雑時の再試行回数（統合仕様10。prov:<id>:congestion_max、既定5、0〜10）。"""
    try:
        return max(0, min(10, int(_setting(pkey(pid, "congestion_max")) or 5)))
    except ValueError:
        return 5


def congestion_wait(pid):
    """混雑時の再試行の間隔（秒。prov:<id>:congestion_wait、既定15、1〜120）。"""
    try:
        return max(1, min(120, int(_setting(pkey(pid, "congestion_wait")) or 15)))
    except ValueError:
        return 15


def uses_congestion_layer(pid):
    """混雑リトライ層を使う接続先か（Z.ai。統合仕様9・コメントの「Z.ai 専用」）。

    さくらの枠超過（429）の扱いはプランと結び付くため ④ で決める。
    """
    return PROVIDERS.get(pid, {}).get("error_style") == "zai"


def display_model(pid):
    """画面に出す実効モデル：フォールバック中ならその先（live:effective_model）。"""
    try:
        import db
        eff = db.get_live("live:effective_model", "")
    except Exception:
        eff = ""
    return eff or model(pid)


def sakura_plan():
    return "free" if _setting(pkey("sakura", "plan")) == "free" else "paid"


def is_free(pid, model_id):
    """料金表（またはプラン）で無料と確かめられたモデルか（仕様36）。

    zai はカタログの free だけ。さくらは無償プランかつ無償枠の対象モデル。
    カタログに無い（手入力の）モデルは常に「課金の可能性あり」で False。
    """
    if pid == "local":
        return True
    m = find_model(pid, model_id)
    if not m:
        return False
    if pid == "sakura":
        return sakura_plan() == "free" and bool(m.get("quota"))
    return bool(m.get("free"))


def model_label(pid, model_id):
    """設定画面・帯に出すモデル名（無料なら「（無料）」を併記）。"""
    m = find_model(pid, model_id)
    name = m["label"] if m else model_id
    return name + ("（無料）" if is_free(pid, model_id) else "")


def thinking_disabled(pid, model_id):
    """思考を止めて送るか（仕様35）。切替可能なモデルで、設定が OFF のときだけ。"""
    m = find_model(pid, model_id)
    return bool(m and m.get("thinking") == "switchable"
                and _setting(pkey(pid, "thinking"), "1") == "0")


# 入力見積もり（変更D）：1.0字／トークン（安全側）＋余白1,024
INPUT_MARGIN_TOKENS = 1024


class InputTooLongError(RuntimeError):
    """入力がモデルの文脈長に入りきらない（切り詰めずに失敗させる・オーナー判断4）。"""


def cap_max_tokens(pid, model_id, allocated, input_chars):
    """外部の max_tokens を min(配分値, max_out, ctx − 入力見積もり) で頭打ちにする。

    入力は切り詰めない。入力見積もりだけで文脈長を使い切る場合は
    InputTooLongError を投げる。カタログに無いモデルは配分値のまま。
    """
    caps = [int(allocated)]
    m = find_model(pid, model_id)
    if m and m.get("max_out"):
        caps.append(int(m["max_out"]))
    if m and m.get("ctx"):
        room = int(m["ctx"]) - int(input_chars) - INPUT_MARGIN_TOKENS
        if room < 1:
            raise InputTooLongError(
                f"入力が長すぎるため送信しませんでした（{m['label']} の文脈長 "
                f"{m['ctx']:,} トークンに対し、入力の見積もりが約 {int(input_chars):,} トークン"
                f"＋余白 {INPUT_MARGIN_TOKENS:,}）。入力は切り詰めません")
        caps.append(room)
    return max(1, min(caps))


def banner_text():
    """外部送信中の帯の文言。ローカルなら空。"""
    pid = active_provider_id()
    if not is_external(pid):
        return ""
    m = display_model(pid)
    fb = "・フォールバック中" if m != model(pid) else ""
    return f"外部送信中：{PROVIDERS[pid]['label']}（{model_label(pid, m)}{fb}）"


def notice_suffix():
    """お知らせ・Chat 通知に添える接続先名。ローカルなら空（従来の文面のまま）。"""
    pid = active_provider_id()
    if not is_external(pid):
        return ""
    return f"［接続先：{PROVIDERS[pid]['label']}／{display_model(pid)}］"


# --- 課金ガード（#41 ④・統合仕様15〜19） -----------------------------------
# 設定キー（外部のみ）：
#   prov:<id>:limit_calls／limit_out_tokens   … 上限（課金モデルを使うには両方とも必須）
#   prov:<id>:usage_calls／usage_out_tokens   … 積み上げた使用量（DB に残り、再起動でも消えない）
#   prov:sakura:month／month_calls／month_warned … さくらの今月の送信回数（無償枠の目安）

SAKURA_FREE_MONTHLY = 3000
SAKURA_WARN_AT = 2700


def is_billable(pid, model_id):
    """課金ガードの対象か：外部で、料金表（さくらはプラン）で無料と確かめられていないモデル。

    ローカルと無料モデル（Z.ai の GLM-4.7/4.5-Flash、さくらの無償プランの対象モデル）は対象外。
    カタログに無い手入力のモデルは課金の可能性ありとして対象にする。
    その他の OpenAI 互換 API（compat）は、無料・有料の判定をせず課金ガードもかけない（例外なし）。
    """
    if not has_billing_guard(pid):
        return False
    return is_external(pid) and not is_free(pid, model_id)


def has_billing_guard(pid):
    """無料・有料の判定と課金の上限を持つ接続先か（Z.ai・さくら。compat は持たない）。"""
    return pid in ("zai", "sakura")


def is_sakura_free(pid):
    return pid == "sakura" and sakura_plan() == "free"


def _int_setting(key):
    try:
        v = int(_setting(key) or 0)
    except ValueError:
        return 0
    return v


def billing_limits(pid):
    """(呼び出し回数, 出力トークン) の上限。どちらかが未設定・0以下なら None。"""
    calls = _int_setting(pkey(pid, "limit_calls"))
    tokens = _int_setting(pkey(pid, "limit_out_tokens"))
    if calls <= 0 or tokens <= 0:
        return None
    return calls, tokens


def billing_usage(pid):
    """(送信した回数, 出力トークン) の積み上げ。"""
    return max(0, _int_setting(pkey(pid, "usage_calls"))), max(0, _int_setting(pkey(pid, "usage_out_tokens")))


def _set(key, value):
    import db
    db.set_setting(key, str(value))


def count_send(pid, billable):
    """送信の直前に呼ぶ：課金モデルなら回数を1増やす（再試行・フォールバックの送信も数える）。
    さくらは、プランにかかわらず今月の送信回数も数える（無償枠の目安）。"""
    if billable:
        _set(pkey(pid, "usage_calls"), billing_usage(pid)[0] + 1)
    if pid == "sakura":
        _count_sakura_month()


def add_billed_tokens(pid, n):
    if n > 0:
        _set(pkey(pid, "usage_out_tokens"), billing_usage(pid)[1] + int(n))


def reset_usage(pid):
    _set(pkey(pid, "usage_calls"), 0)
    _set(pkey(pid, "usage_out_tokens"), 0)


def _this_month():
    import time
    return time.strftime("%Y-%m", time.localtime())


def sakura_month_calls():
    """今月のさくらへの送信回数（アプリからの送信分の目安）。月が変わったら0。"""
    if _setting(pkey("sakura", "month")) != _this_month():
        return 0
    return max(0, _int_setting(pkey("sakura", "month_calls")))


def _count_sakura_month():
    month = _this_month()
    if _setting(pkey("sakura", "month")) != month:
        _set(pkey("sakura", "month"), month)
        _set(pkey("sakura", "month_calls"), 0)
        _set(pkey("sakura", "month_warned"), "")
    n = sakura_month_calls() + 1
    _set(pkey("sakura", "month_calls"), n)
    if is_sakura_free("sakura") and n >= SAKURA_WARN_AT and _setting(pkey("sakura", "month_warned")) != month:
        _set(pkey("sakura", "month_warned"), month)
        try:
            import popups
            popups.push("sakura_quota", "さくらの無償枠が残りわずかです",
                        f"今月のさくらの AI Engine への送信が {n:,} 回になりました（無償枠は月 "
                        f"{SAKURA_FREE_MONTHLY:,} リクエスト。アプリからの送信分の目安です）。"
                        "枠を超えるとレート制御がかかり、生成が失敗するようになります",
                        group="sakura_quota")
        except Exception:
            pass
