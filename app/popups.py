"""全画面ポップアップの未読置き場（#41 PR ③・統合仕様13）。

live_state 表に `popup:<連番>`（JSON）で未読を貯め、`GET /popups.json` で渡し、
`POST /popups/{id}/ack` で既読（削除）にする。表示は全ページ共通の /popups.js が
最前面のモーダルで行う。

本文はプレーンテキストで持ち、画面へは JS の textContent で入れる（HTML として
解釈させない）。そのためサーバー側では HTML エスケープせず、制御文字の除去と
長さの上限だけを掛ける（エスケープすると textContent では「&lt;」がそのまま見えるため）。
同じジョブのフォールバック通知などは group を付けて、最新の1件に集約する（変更E）。
"""
import json
import time

import db

MAX_UNREAD = 20
_SEQ_KEY = "popup_seq"


def _clean(text, limit):
    s = "".join(ch for ch in str(text or "") if ch in "\n\t" or ch.isprintable())
    return s[:limit]


def push(kind, title, body, group=None):
    """未読のポップアップを積む。group が同じ未読は置き換える（最新1件に集約）。"""
    if group:
        for r in db.q("SELECT key, value FROM live_state WHERE key LIKE 'popup:%'"):
            try:
                if json.loads(r["value"]).get("group") == group:
                    db.run("DELETE FROM live_state WHERE key=?", (r["key"],))
            except ValueError:
                db.run("DELETE FROM live_state WHERE key=?", (r["key"],))
    try:
        seq = int(db.get_live(_SEQ_KEY, "0") or 0) + 1
    except ValueError:
        seq = 1
    db.set_live(_SEQ_KEY, str(seq))
    item = {"id": seq, "kind": _clean(kind, 40), "title": _clean(title, 200),
            "body": _clean(body, 2000), "group": group, "at": time.time()}
    db.set_live(f"popup:{seq}", json.dumps(item, ensure_ascii=False))
    # 古い未読は上限で切る（積み上がって画面を塞ぎ続けないように）
    items = unread()
    for old in items[:-MAX_UNREAD]:
        ack(old["id"])
    return seq


def unread():
    """未読を古い順に返す。"""
    out = []
    for r in db.q("SELECT key, value FROM live_state WHERE key LIKE 'popup:%'"):
        try:
            item = json.loads(r["value"])
            int(item["id"])
        except (ValueError, KeyError, TypeError):
            continue
        out.append({k: item.get(k) for k in ("id", "kind", "title", "body", "at")})
    out.sort(key=lambda x: int(x["id"]))
    return out


def ack(popup_id):
    """既読にする（削除）。数字以外の ID は無視する。"""
    try:
        pid = int(popup_id)
    except (TypeError, ValueError):
        return False
    db.run("DELETE FROM live_state WHERE key=?", (f"popup:{pid}",))
    return True


# 全ページ共通の表示スクリプト。本文は textContent で入れ、HTML として解釈させない
POPUP_JS = r"""(function(){
  var showing = false;
  function show(p){
    showing = true;
    var o = document.createElement('div');
    o.id = 'nh-popup';
    o.setAttribute('role', 'alertdialog');
    o.setAttribute('aria-modal', 'true');
    o.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.65);z-index:2147483000;display:flex;align-items:center;justify-content:center';
    var b = document.createElement('div');
    b.style.cssText = 'background:#1e2430;color:#eee;max-width:36em;width:90%;padding:1.2em 1.4em;border-radius:10px;border:2px solid #e8a33d;box-shadow:0 8px 30px rgba(0,0,0,.5)';
    var h = document.createElement('h2');
    h.textContent = p.title || 'お知らせ';
    var t = document.createElement('p');
    t.style.whiteSpace = 'pre-wrap';
    t.textContent = p.body || '';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '確認しました';
    btn.onclick = function(){
      fetch('/popups/' + encodeURIComponent(p.id) + '/ack', {method: 'POST', credentials: 'same-origin'})
        .catch(function(){}).then(function(){ o.remove(); showing = false; poll(); });
    };
    b.appendChild(h); b.appendChild(t); b.appendChild(btn);
    o.appendChild(b);
    document.body.appendChild(o);
    btn.focus();
  }
  function poll(){
    if (showing) return;
    fetch('/popups.json', {credentials: 'same-origin', cache: 'no-store'})
      .then(function(r){ return r.ok ? r.json() : {popups: []}; })
      .then(function(j){ if (!showing && j.popups && j.popups.length) show(j.popups[0]); })
      .catch(function(){});
  }
  poll();
  setInterval(poll, 5000);
})();
"""
