"""推論の接続先（プロバイダ）とモデルのカタログ（#41）。

PR ①（接続先の抽象化）の時点では、実際に使う接続先はローカル（XeStrata）
だけで、外部（Z.ai・さくらの AI Engine）はまだ選べない。外部の定義は
PR ② 以降で送受信（llm._transport_external）と設定画面をつなぐための
土台として置いている。

数値の出典（2026-12-02 時点）：
- URL・思考の返し方・出力上限：#41 の Phase 0（実キーでの確認、Muse）
- 料金：Z.ai 公式の料金ページ（https://docs.z.ai/guides/overview/pricing）
  の 2026-12-02 23:19 時点の写し（オーナー確認）。無料のテキストモデルは
  GLM-4.7-Flash と GLM-4.5-Flash の2つだけ。カタログに無いモデル名は、
  常に「課金の可能性あり」として扱う（統合仕様3）
"""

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
        "models_path": None,
        "slots_path": None,
        "error_style": "zai",  # 429 等の本文に業務コード（error.code）を持つ
        "selectable": False,   # PR ② で True にする
    },
    "sakura": {
        "label": "さくらの AI Engine",
        "external": True,
        "base_url": "https://api.ai.sakura.ad.jp/v1",
        "chat_path": "/chat/completions",
        "models_path": "/models",  # 接続テストに使える（無償枠を消費しない）
        "slots_path": None,
        "error_style": "openai",
        "selectable": False,   # PR ② で True にする
    },
}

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
}


def active_provider_id():
    """いま使う接続先の ID。

    PR ① ではローカル固定（外部はまだ選べない）。PR ② で設定 `llm_provider`
    （既定 local）を読み、選べる接続先（selectable）に限って返すようにする。
    """
    return "local"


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
