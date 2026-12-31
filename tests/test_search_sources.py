"""#51：Web検索で調べる辞典の選択と、ピクシブ百科事典・ニコニコ大百科の site: 検索。

実通信はしない（search.web_search などを差し替える）。
"""
import pytest

import db
import search


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    db.run("DELETE FROM settings WHERE key='search_sources'")
    monkeypatch.setattr(search, "MOCK", False)
    yield
    db.run("DELETE FROM settings WHERE key='search_sources'")


def _fake_web(monkeypatch, hits_by_site=None):
    queries = []

    def web(query, n=5, errors=None):
        queries.append(query)
        for domain, hits in (hits_by_site or {}).items():
            if f"site:{domain}" in query:
                return hits
        if "site:" in query:
            return []
        return [{"title": "Web の結果", "url": "https://example.com/x", "snippet": "一般の抜粋"}]

    monkeypatch.setattr(search, "web_search", web)
    return queries


def _no_mediawiki(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("選ばれていない辞典を呼んではいけない")
    for fn in ("wiktionary_extract", "wikipedia_extract", "wikipedia_search_titles"):
        monkeypatch.setattr(search, fn, boom)


PIXIV_HITS = [
    {"title": "てぇてぇ (てぇてぇ)とは【ピクシブ百科事典】", "url": "https://dic.pixiv.net/a/てぇてぇ",
     "snippet": "尊いの崩し"},
    {"title": "編集履歴", "url": "https://dic.pixiv.net/history/てぇてぇ/1", "snippet": "荒らし"},
    {"title": "なりすまし", "url": "https://dic.pixiv.net.evil.example/a/x", "snippet": "別ドメイン"},
    {"title": "http 以外", "url": "javascript:alert(1)", "snippet": "x"},
]


def test_default_is_all_sources():
    assert search.enabled_sources() == set(search.SOURCE_IDS)
    db.set_setting("search_sources", "pixiv,unknown")
    assert search.enabled_sources() == {"pixiv"}
    db.set_setting("search_sources", "unknown-only")
    assert search.enabled_sources() == set(search.SOURCE_IDS)  # 不明な値だけなら全部


def test_site_search_keeps_only_article_pages(monkeypatch):
    queries = _fake_web(monkeypatch, {"dic.pixiv.net": PIXIV_HITS})
    hits = search.site_search("てぇてぇ", "pixiv")
    assert [h["url"] for h in hits] == ["https://dic.pixiv.net/a/てぇてぇ"]
    assert queries == ["てぇてぇ site:dic.pixiv.net"]


def test_lookup_word_uses_only_selected_sources(monkeypatch):
    db.set_setting("search_sources", "pixiv")
    _no_mediawiki(monkeypatch)
    queries = _fake_web(monkeypatch, {"dic.pixiv.net": PIXIV_HITS})
    memo = search.lookup_word("てぇてぇ")
    assert "（出典：ピクシブ百科事典／利用者の投稿による辞典の抜粋" in memo
    assert "dic.pixiv.net/a/" in memo and "/history/" not in memo
    assert "Web検索の抜粋" not in memo
    assert queries == ["てぇてぇ site:dic.pixiv.net"]  # Web全体・ニコニコには問い合わせない


def test_lookup_word_all_sources(monkeypatch):
    monkeypatch.setattr(search, "wiktionary_extract", lambda t, errors=None: "辞書の意味")
    monkeypatch.setattr(search, "wikipedia_extract", lambda t, lang="ja", errors=None: None)
    monkeypatch.setattr(search, "wikipedia_search_titles", lambda q, lang="ja", n=5, errors=None: [])
    nico = [{"title": "てぇてぇとは", "url": "https://dic.nicovideo.jp/a/てぇてぇ", "snippet": "ネタ"}]
    queries = _fake_web(monkeypatch, {"dic.pixiv.net": PIXIV_HITS, "dic.nicovideo.jp": nico})
    memo = search.lookup_word("てぇてぇ")
    for s in ("（出典：日本語 Wiktionary）", "（出典：ピクシブ百科事典", "（出典：ニコニコ大百科",
              "（Web検索の抜粋）"):
        assert s in memo
    assert "てぇてぇ 意味 とは" in queries


def test_nothing_found_raises(monkeypatch):
    db.set_setting("search_sources", "nicopedia")
    _no_mediawiki(monkeypatch)
    _fake_web(monkeypatch, {})
    with pytest.raises(search.LookupNotFound, match="Web検索で調べる辞典"):
        search.lookup_word("存在しない語")


def test_lookup_word_network_error_is_distinct_from_not_found(monkeypatch):
    """#82：辞典への問い合わせ失敗は「見つからなかった」と別のエラーにする。"""
    db.set_setting("search_sources", "web")
    monkeypatch.setattr(search, "MOCK", False)

    def boom(*a, **k):
        raise ConnectionError("offline")

    monkeypatch.setattr(search, "_get", boom)
    with pytest.raises(search.LookupNetworkError, match=search.LOOKUP_NETWORK):
        search.lookup_word("量子もつれ")


def test_lookup_word_http_error_is_network_error(monkeypatch):
    """#82：HTTP 4xx も問い合わせ失敗として通信エラー側にする。"""
    db.set_setting("search_sources", "web")
    monkeypatch.setattr(search, "MOCK", False)

    def boom(*a, **k):
        req = search.httpx.Request("GET", "https://html.duckduckgo.com/html/")
        resp = search.httpx.Response(403, request=req)
        resp.raise_for_status()

    monkeypatch.setattr(search, "_get", boom)
    with pytest.raises(search.LookupNetworkError, match=search.LOOKUP_NETWORK):
        search.lookup_word("量子もつれ")


def test_lookup_partial_failure_succeeds_when_another_source_hits(monkeypatch):
    """#82：一部辞典が失敗しても、別の辞典でヒットすれば成功とする。"""
    db.set_setting("search_sources", "wikipedia,web")
    monkeypatch.setattr(search, "MOCK", False)

    def wiki_fail(term, lang="ja", errors=None):
        if errors is not None:
            errors.append(ConnectionError("wikipedia down"))
        return None

    monkeypatch.setattr(search, "wikipedia_extract", wiki_fail)
    monkeypatch.setattr(search, "wikipedia_search_titles",
                        lambda q, lang="ja", n=5, errors=None: [])
    monkeypatch.setattr(
        search, "web_search",
        lambda q, n=5, errors=None: [
            {"title": "量子もつれ", "url": "https://example.com/q", "snippet": "解説"}])
    memo = search.lookup_word("量子もつれ")
    assert "（Web検索の抜粋）" in memo


def test_lookup_partial_failure_without_hits_is_network_error(monkeypatch):
    """#82：どこにもヒットせず、かつ一部辞典が失敗していれば通信エラーにする。"""
    db.set_setting("search_sources", "wikipedia,web")
    monkeypatch.setattr(search, "MOCK", False)
    monkeypatch.setattr(search, "wikipedia_extract",
                        lambda t, lang="ja", errors=None: None)
    monkeypatch.setattr(search, "wikipedia_search_titles",
                        lambda q, lang="ja", n=5, errors=None: [])

    def web_fail(q, n=5, errors=None):
        if errors is not None:
            errors.append(ConnectionError("ddg down"))
        return []

    monkeypatch.setattr(search, "web_search", web_fail)
    with pytest.raises(search.LookupNetworkError, match=search.LOOKUP_NETWORK):
        search.lookup_word("存在しない語")


def test_character_material_with_nicopedia_only(monkeypatch):
    db.set_setting("search_sources", "nicopedia")
    _no_mediawiki(monkeypatch)
    nico = [{"title": "キャラ", "url": "https://dic.nicovideo.jp/a/キャラ", "snippet": "一人称は僕"}]
    queries = _fake_web(monkeypatch, {"dic.nicovideo.jp": nico})
    memo = search.gather_character_material("キャラ", "作品")
    assert "（出典：ニコニコ大百科" in memo and "一人称は僕" in memo
    assert queries == ["作品 キャラ site:dic.nicovideo.jp"]
