"""画面の JavaScript 定数（#16 段階1で main.py から分離）。

いずれも通常文字列（f-string ではない）で、page() 等が差し込む。
"""


POLL_SCRIPT = """
<script>
(function(){
  var url = __URL__;
  function swap(id, html){
    var el = document.getElementById(id);
    if(!el || el.innerHTML === html) return;
    var opens = [];
    var ds = el.querySelectorAll('details');
    for(var i=0;i<ds.length;i++) opens.push(ds[i].open);
    el.innerHTML = html;
    var nd = el.querySelectorAll('details');
    for(var j=0;j<nd.length && j<opens.length;j++) if(opens[j]) nd[j].open = true;
  }
  // 未送信の入力（書きかけの文）があるか。初期値と違う textarea・入力欄・
  // チェックが1つでもあれば「記入中」とみなす。
  function dirty(){
    var els = document.querySelectorAll('textarea, input');
    for(var i=0;i<els.length;i++){
      var e = els[i];
      if(e.type === 'hidden' || e.type === 'file' || e.type === 'submit' || e.type === 'button') continue;
      if(e.type === 'checkbox' || e.type === 'radio'){
        if(e.checked !== e.defaultChecked) return true;
      } else if(e.value !== e.defaultValue) return true;
    }
    return false;
  }
  function tick(){
    fetch(url).then(function(r){ return r.json(); }).then(function(j){
      if(j.stop) return;
      var wantReload = !!j.reload;
      var nearBottom = (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 240);
      var regions = j.regions || {};
      for(var id in regions) swap(id, regions[id]);
      var texts = j.texts || {};
      for(var tid in texts){
        var e = document.getElementById(tid);
        if(e && e.textContent !== texts[tid]) e.textContent = texts[tid];
      }
      var styles = j.styles || {};
      for(var sid in styles){
        var se = document.getElementById(sid);
        if(se && se.style.cssText !== styles[sid]) se.style.cssText = styles[sid];
      }
      if(nearBottom) window.scrollTo(0, document.documentElement.scrollHeight);
      // 生成終了時の確定リロードは、未送信の入力がある間は行わない
      // （書きかけの文が消えるため）。送信すれば画面遷移で確定表示になるし、
      // 入力を初期値に戻せば次のポーリングでリロードされる。
      if(wantReload && !dirty()){ location.reload(); return; }
      setTimeout(tick, 4000);
    }).catch(function(){ setTimeout(tick, 8000); });
  }
  setTimeout(tick, 4000);
})();
</script>
"""


FOLD_SCRIPT = """
<script>
// 本文（1次出力）の折りたたみ状態を WEB セッション内で覚える：
// 一度折りたたんだら、ほかの章でも折りたたんだ状態で始まる（開き直したらそちらを覚える）。
(function(){
  var KEY = 'nh:fold:draft';
  var d = document.querySelector("details[data-fold='draft']");
  if(!d) return;
  try{
    var v = sessionStorage.getItem(KEY);
    if(v === 'closed') d.removeAttribute('open');
    else if(v === 'open') d.setAttribute('open', '');
  }catch(e){}
  d.addEventListener('toggle', function(){
    try{ sessionStorage.setItem(KEY, d.open ? 'open' : 'closed'); }catch(e){}
  });
})();
</script>
"""


SIDEBAR_SCRIPT = """
<script>
(function(){
  function tick(){
    fetch('/sidebar.json').then(function(r){ return r.json(); }).then(function(j){
      var el = document.getElementById('dyn-side');
      var html = (j.regions || {})['dyn-side'];
      if(el && html && el.innerHTML !== html) el.innerHTML = html;
      setTimeout(tick, 10000);
    }).catch(function(){ setTimeout(tick, 15000); });
  }
  setTimeout(tick, 10000);
})();
</script>
"""


UX_SCRIPT = """
<script>
// UI改善（Grok提案 Issue #2 の 1・2・4）：全ページ共通。
// 1) フォーム二重押し防止：送信したらそのフォームのボタンを無効化し、
//    押したボタンを「処理中…」にする。復帰は送信後の画面遷移（リロード）で
//    自然に行われる。サーバー側でも enqueue が同一ジョブの重複を弾く。
// 2) <pre> へのコピーボタン自動付与：逐次更新で差し替わった <pre> にも
//    MutationObserver で追随する。LAN内 http では Clipboard API が
//    使えない場合があるため execCommand へフォールバックする。
// 4) サイドバーの折りたたみ：状態は localStorage に記憶する。
(function(){
  var layout = document.querySelector('.layout');
  var sideBtn = document.getElementById('side-toggle');
  function applySide(collapsed){
    if(!layout) return;
    if(collapsed) layout.classList.add('side-collapsed');
    else layout.classList.remove('side-collapsed');
    if(sideBtn){
      sideBtn.textContent = collapsed ? '▶' : '◀';
      sideBtn.title = collapsed ? 'サイドバーを広げる' : 'サイドバーを折りたたむ';
    }
  }
  var collapsed = false;
  try{ collapsed = localStorage.getItem('nh:sidebar') === 'collapsed'; }catch(e){}
  applySide(collapsed);
  if(sideBtn) sideBtn.addEventListener('click', function(){
    collapsed = !collapsed;
    try{ localStorage.setItem('nh:sidebar', collapsed ? 'collapsed' : 'open'); }catch(e){}
    applySide(collapsed);
  });

  document.addEventListener('submit', function(e){
    if(e.defaultPrevented) return;  // confirm() 等で中止された送信は対象外
    var btns = e.target.querySelectorAll('button');
    for(var i=0;i<btns.length;i++){
      if(btns[i] === e.submitter) btns[i].textContent = '処理中…';
    }
    // 無効化はフォームデータの構築が終わるまで遅らせる。送信と同時に
    // disabled にすると、押したボタン自身の name/value が送信データから
    // 落ちる（範囲指定フォームの range_mode が欠けて 422 になった実例あり）。
    setTimeout(function(){
      for(var i=0;i<btns.length;i++) btns[i].disabled = true;
    }, 0);
  });

  // 3) トースト通知（Issue #2 提案3の簡易版）：data-toast 属性のあるフォームの
  //    送信時にメッセージを sessionStorage へ控え、303 リダイレクト後の
  //    ページ読み込み時に右上へ3秒表示する。フル AJAX 化はせず、現行の
  //    「送信→リダイレクト→再表示」の作りのまま「保存できた」ことを伝える。
  function showToast(msg){
    var t = document.getElementById('nhToast');
    if(!t){
      t = document.createElement('div');
      t.id = 'nhToast';
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.classList.add('show');
    setTimeout(function(){ t.classList.remove('show'); }, 3000);
  }
  try{
    var pendingToast = sessionStorage.getItem('nh:toast');
    if(pendingToast){
      sessionStorage.removeItem('nh:toast');
      showToast(pendingToast);
    }
  }catch(e){}
  document.addEventListener('submit', function(e){
    if(e.defaultPrevented) return;
    var msg = e.target.getAttribute && e.target.getAttribute('data-toast');
    if(msg){
      try{ sessionStorage.setItem('nh:toast', msg); }catch(err){}
    }
  });

  function copyText(text, done){
    function fallback(){
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try{ document.execCommand('copy'); }catch(e){}
      document.body.removeChild(ta); done();
    }
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(done, fallback);
    } else fallback();
  }
  function attachCopy(pre){
    if(pre.getAttribute('data-copy') === '1') return;
    pre.setAttribute('data-copy', '1');
    var wrap = document.createElement('div');
    wrap.className = 'copy-wrap';
    pre.parentNode.insertBefore(wrap, pre);
    wrap.appendChild(pre);
    var b = document.createElement('button');
    b.type = 'button'; b.className = 'copy-btn'; b.textContent = 'コピー';
    b.addEventListener('click', function(){
      copyText(pre.innerText, function(){
        b.textContent = 'コピーしました';
        setTimeout(function(){ b.textContent = 'コピー'; }, 1600);
      });
    });
    wrap.appendChild(b);
  }
  function attachAll(){
    var pres = document.querySelectorAll('pre');
    for(var i=0;i<pres.length;i++) attachCopy(pres[i]);
  }
  attachAll();
  if(window.MutationObserver && document.body){
    new MutationObserver(function(){ attachAll(); })
      .observe(document.body, {childList:true, subtree:true});
  }
})();
</script>
"""


_DROP_OVERLAY = ("<div id='dropOverlay' style='display:none;position:fixed;inset:0;"
                 "background:rgba(36,150,237,.13);border:3px dashed #2496ed;z-index:9999;"
                 "pointer-events:none;text-align:center;padding-top:42vh;font-size:1.25em;"
                 "font-weight:bold;color:#1b6ac9'>__MSG__</div>")


_DROP_JS_COMMON = """
  var overlay = document.getElementById('dropOverlay');
  function hasFiles(e) {
    return e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') >= 0;
  }
  window.addEventListener('dragover', function (e) {
    if (hasFiles(e)) { e.preventDefault(); overlay.style.display = 'block'; }
  });
  window.addEventListener('dragleave', function (e) {
    if (!e.relatedTarget) overlay.style.display = 'none';
  });
"""


DROP_SCRIPT_WORK = (
    _DROP_OVERLAY.replace("__MSG__", "TXTファイルをドロップすると素材に追加します")
    + "<script>(function () {" + _DROP_JS_COMMON + """
  window.addEventListener('drop', function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault();
    overlay.style.display = 'none';
    var f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!f) return;
    var fd = new FormData();
    fd.append('file', f);
    fetch('/works/__WID__/upload', { method: 'POST', body: fd })
      .then(function (r) {
        // 失敗（空ファイル・不正な名前・サイズ超過など）を黙って再読み込みで消さない
        if (!r.ok) { return r.text().then(function (t) { alert(t || ('アップロードに失敗しました（HTTP ' + r.status + '）')); }); }
        location.reload();
      })
      .catch(function () { alert('アップロードに失敗しました（通信エラー）'); });
  });
})();</script>""")


DROP_SCRIPT_INDEX = (
    _DROP_OVERLAY.replace("__MSG__", "TXTファイルをドロップすると作成フォームにセットします")
    + "<script>(function () {" + _DROP_JS_COMMON + """
  var form = document.querySelector('form[action="/works"]');
  var input = form ? form.querySelector('input[name="source_file"]') : null;
  var dropped = null;
  var s = document.getElementById('srcName');
  var clr = document.getElementById('srcClear');
  function showFile(name) {
    if (s) s.textContent = name ? '選択中: ' + name : '';
    if (clr) clr.style.display = name ? '' : 'none';
  }
  if (input) input.addEventListener('change', function () {
    dropped = null;
    showFile(input.files && input.files[0] ? input.files[0].name : '');
  });
  if (clr) clr.addEventListener('click', function () {
    dropped = null;
    if (input) input.value = '';
    showFile('');
  });
  window.addEventListener('drop', function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault();
    overlay.style.display = 'none';
    var f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!f || !input) return;
    dropped = f;
    try { input.files = e.dataTransfer.files; } catch (err) {}
    showFile(f.name);
  });
  if (form) form.addEventListener('submit', function (e) {
    if (dropped && input && (!input.files || !input.files.length)) {
      e.preventDefault();
      var fd = new FormData(form);
      fd.set('source_file', dropped);
      fetch('/works', { method: 'POST', body: fd })
        .then(function (r) {
          if (!r.ok) { return r.text().then(function (t) { alert(t || ('作成に失敗しました（HTTP ' + r.status + '）')); }); }
          location.href = r.url;
        })
        .catch(function () { alert('作成に失敗しました（通信エラー）'); });
    }
  });
})();</script>""")


