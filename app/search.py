"""Web検索（用語の意味・キャラクター資料用）。

検索されるのはユーザーが入力した単語やキャラクター名だけ。本文（原稿）は外部に送らない。
キー不要のソースを使う：日本語 Wiktionary / Wikipedia（MediaWiki API）と DuckDuckGo HTML。
ピクシブ百科事典・ニコニコ大百科は、DuckDuckGo の site: 絞り込みで抜粋だけを取る
（両サイトには直接アクセスしない・#51）。どの辞典を使うかは設定 search_sources で選ぶ。
MOCK_LLM=1 のときは疑似結果を返す。
"""
import html as htmllib
import os
import re
from urllib.parse import urlparse

import httpx

MOCK = os.environ.get("MOCK_LLM", "0") == "1"
UA = {"User-Agent": "novel-harness/0.4 (personal local research tool)"}
TIMEOUT = 20

# 調べる辞典（#51）：(ID, 設定画面の表示名)。設定 search_sources にカンマ区切りで保存し、
# 未設定なら全部使う
SOURCES = [
    ("wiktionary", "日本語 Wiktionary（辞書的な意味）"),
    ("wikipedia", "Wikipedia（一般的な事柄・作品の概要）"),
    ("pixiv", "ピクシブ百科事典（キャラクター・ファン用語）"),
    ("nicopedia", "ニコニコ大百科（ネットスラング・ネタ）"),
    ("web", "Web全体（DuckDuckGo の上位の抜粋）"),
]
SOURCE_IDS = [sid for sid, _ in SOURCES]

# 利用者の投稿による辞典：DuckDuckGo の site: 絞り込みで記事本体（/a/）の抜粋だけを使う
SITE_DICTS = {
    "pixiv": {"domain": "dic.pixiv.net", "label": "ピクシブ百科事典"},
    "nicopedia": {"domain": "dic.nicovideo.jp", "label": "ニコニコ大百科"},
}
UGC_NOTE = "利用者の投稿による辞典の抜粋。誤りや荒らしが混ざることがあるため、鵜呑みにしないこと"


def enabled_sources():
    """使う辞典の ID の集合（未設定・空・不明な値だけなら全部）。"""
    try:
        import db
        raw = db.get_setting("search_sources", "")
    except Exception:
        raw = ""
    picked = {x.strip() for x in (raw or "").split(",") if x.strip() in SOURCE_IDS}
    return picked or set(SOURCE_IDS)


def _get(url, params=None):
    with httpx.Client(timeout=TIMEOUT, headers=UA, follow_redirects=True) as c:
        r = c.get(url, params=params)
        r.raise_for_status()
        return r


def _note_error(errors, exc):
    """errors が渡されていれば通信失敗を記録する（用語チェックの再試行判定用・#82）。"""
    if errors is not None:
        errors.append(exc)


def wikipedia_extract(term, lang="ja", errors=None):
    """Wikipedia の記事本文（冒頭中心）を返す。なければ None。"""
    if MOCK:
        return f"（モック）{term}は、作品内に登場する重要な要素である。詳細な設定が存在する。"
    try:
        r = _get(f"https://{lang}.wikipedia.org/w/api.php", {
            "action": "query", "prop": "extracts", "explaintext": 1,
            "titles": term, "format": "json", "redirects": 1})
        pages = r.json()["query"]["pages"]
        for p in pages.values():
            ex = (p.get("extract") or "").strip()
            if ex:
                return ex
        return None
    except Exception as e:
        _note_error(errors, e)
        return None


def wikipedia_search_titles(query, lang="ja", n=5, errors=None):
    """Wikipedia のタイトル検索（あいまい検索用）。"""
    if MOCK:
        return [query]
    try:
        r = _get(f"https://{lang}.wikipedia.org/w/api.php", {
            "action": "opensearch", "search": query, "limit": n, "format": "json"})
        return r.json()[1]
    except Exception as e:
        _note_error(errors, e)
        return []


def wiktionary_extract(term, errors=None):
    """日本語 Wiktionary の項目本文を返す。なければ None。"""
    if MOCK:
        return f"{term}\n【名詞】（モック）新しい概念を指す造語。作品内で用いられる。"
    try:
        r = _get("https://ja.wiktionary.org/w/api.php", {
            "action": "query", "prop": "extracts", "explaintext": 1,
            "titles": term, "format": "json", "redirects": 1})
        pages = r.json()["query"]["pages"]
        for p in pages.values():
            ex = (p.get("extract") or "").strip()
            if ex:
                return ex
        return None
    except Exception as e:
        _note_error(errors, e)
        return None


def web_search(query, n=5, errors=None):
    """DuckDuckGo HTML から検索結果（タイトル/URL/スニペット）を返す。"""
    if MOCK:
        return [{"title": f"{query}とは（モック百科）",
                 "url": "https://example.invalid/mock",
                 "snippet": f"（モック）{query}についての解説。言い回しや特徴がまとめられている。"}]
    try:
        r = _get("https://html.duckduckgo.com/html/", {"q": query})
        text = r.text
        results = []
        for m in re.finditer(
                r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</',
                text, re.S):
            url = htmllib.unescape(m.group(1))
            mm = re.search(r"uddg=([^&]+)", url)
            if mm:
                from urllib.parse import unquote
                url = unquote(mm.group(1))
            title = re.sub(r"<[^>]+>", "", htmllib.unescape(m.group(2))).strip()
            snippet = re.sub(r"<[^>]+>", "", htmllib.unescape(m.group(3))).strip()
            if title:
                results.append({"title": title, "url": url, "snippet": snippet})
            if len(results) >= n:
                break
        return results
    except Exception as e:
        _note_error(errors, e)
        return []


def site_search(query, sid, n=3, errors=None):
    """ピクシブ百科事典・ニコニコ大百科を DuckDuckGo の site: 絞り込みで検索する（#51）。

    記事本体（パスが /a/ で始まるもの）だけを残し、編集履歴（/history/）などは除く
    （荒らされた編集履歴のページが検索結果に出ることがあるため）。
    """
    domain = SITE_DICTS[sid]["domain"]
    if MOCK:
        return [{"title": f"{query}（モック・{SITE_DICTS[sid]['label']}）",
                 "url": f"https://{domain}/a/mock",
                 "snippet": f"（モック）{query}についての解説。"}]
    out = []
    for r in web_search(f"{query} site:{domain}", n=n * 3, errors=errors):
        u = urlparse(r.get("url") or "")
        if u.scheme in ("http", "https") and u.hostname == domain and u.path.startswith("/a/"):
            out.append(r)
        if len(out) >= n:
            break
    return out


def _site_parts(query, srcs, n=3, errors=None):
    """選ばれた利用者投稿の辞典の抜粋を、出典と注意書き付きで返す。"""
    parts = []
    for sid in ("pixiv", "nicopedia"):
        if sid not in srcs:
            continue
        hits = site_search(query, sid, n=n, errors=errors)
        if hits:
            parts.append(f"\n（出典：{SITE_DICTS[sid]['label']}／{UGC_NOTE}）")
            for r in hits:
                parts.append(f"- {r['title']}：{r['snippet']}（{r['url']}）")
    return parts


# 用語チェックが「見つからなかった」と「通信エラー」を見分けるための例外（#82）。
# 既存の except RuntimeError 互換のため RuntimeError を継承する。
LOOKUP_NOT_FOUND = "検索結果が得られませんでした"
LOOKUP_NETWORK = "検索先との通信に失敗しました"


class LookupNotFound(RuntimeError):
    """辞典への問い合わせはできたが、ヒットが無かった。"""


class LookupNetworkError(RuntimeError):
    """見つからず、かつ辞典への問い合わせ自体が失敗した。"""


def lookup_word(term):
    """単語の意味を調べ、用語メモのテキストを返す（調べる辞典は設定で選ぶ・#51）。

    何も見つからなければ LookupNotFound。
    見つからず、かつ辞典への問い合わせ自体が失敗していれば LookupNetworkError（#82）。
    """
    srcs = enabled_sources()
    parts = [f"【用語】{term}"]
    found = False
    errors = []
    if "wiktionary" in srcs:
        wk = wiktionary_extract(term, errors=errors)
        if wk:
            found = True
            parts.append(f"\n（出典：日本語 Wiktionary）\n{wk[:3000]}")
    if "wikipedia" in srcs:
        wp = wikipedia_extract(term, errors=errors)
        if wp:
            found = True
            parts.append(f"\n（出典：Wikipedia）\n{wp[:3000]}")
        elif not found:  # 従来どおり、何も見つかっていないときだけあいまい検索する
            titles = wikipedia_search_titles(term, errors=errors)
            for t in titles[:2]:
                wp2 = wikipedia_extract(t, errors=errors)
                if wp2:
                    found = True
                    parts.append(f"\n（出典：Wikipedia「{t}」）\n{wp2[:2000]}")
                    break
    site = _site_parts(term, srcs, errors=errors)
    if site:
        found = True
        parts.extend(site)
    if "web" in srcs:
        web = web_search(term + " 意味 とは", errors=errors)
        if web:
            found = True
            parts.append("\n（Web検索の抜粋）")
            for r in web:
                parts.append(f"- {r['title']}：{r['snippet']}（{r['url']}）")
    if not found:
        # 一部の辞典だけ失敗し、どこにもヒットが無いときは通信エラー側にする。
        # ヒットが1件でもあれば、他辞典の失敗は無視して成功とする。
        if errors:
            raise LookupNetworkError(
                f"{LOOKUP_NETWORK}。NAS のインターネット接続を確認してください。")
        raise LookupNotFound(
            f"{LOOKUP_NOT_FOUND}。NAS のインターネット接続や単語の表記、"
            "設定画面の「Web検索で調べる辞典」を確認してください。")
    return "\n".join(parts)


def gather_character_material(name, origin=""):
    """キャラクター資料の素材（Web上の公開情報）を集める（調べる辞典は設定で選ぶ・#51）。"""
    srcs = enabled_sources()
    label = f"{origin} {name}".strip()
    parts = [f"【調査対象】{label}"]
    found = False
    if "wikipedia" in srcs:
        for t in dict.fromkeys([name] + wikipedia_search_titles(label, n=4)):
            wp = wikipedia_extract(t)
            if wp:
                found = True
                parts.append(f"\n（Wikipedia「{t}」）\n{wp[:5000]}")
                break
    site = _site_parts(label, srcs, n=4)
    if site:
        found = True
        parts.extend(site)
    if "web" in srcs:
        for q in (f"{label} キャラクター プロフィール", f"{label} 口癖 一人称 言い方"):
            web = web_search(q, n=4)
            if web:
                found = True
                parts.append(f"\n（Web検索：{q}）")
                for r in web:
                    parts.append(f"- {r['title']}：{r['snippet']}（{r['url']}）")
    if not found:
        raise RuntimeError("キャラクター資料が見つかりませんでした。名前や作品名の表記、"
                           "設定画面の「Web検索で調べる辞典」を確認してください。")
    return "\n".join(parts)
