"""画面の CSS（#16 段階1で main.py から分離）。"""


CSS = """
*{box-sizing:border-box}
body{font-family:'Segoe UI',sans-serif;margin:0;line-height:1.6;background:#f4f5f7;color:#222}
.layout{display:flex;min-height:100vh}
.sidebar{width:280px;flex:0 0 280px;background:#17191d;color:#dfe3e8;padding:1em .8em;position:sticky;top:0;height:100vh;overflow-y:auto}
.sidebar a{color:#dfe3e8;text-decoration:none}
.brand{font-size:1.15em;font-weight:700;padding:.2em .4em .8em}
.side-sec{font-size:.78em;color:#8b93a1;text-transform:uppercase;letter-spacing:.08em;margin:1em .4em .3em}
.ws-item{display:block;padding:.45em .6em;border-radius:8px;margin:.15em 0}
.ws-item:hover{background:#23262d}
.ws-item.active{background:#2e6fdb;color:#fff}
.ws-item .st{display:block;font-size:.75em;color:#9aa3af}
.ws-item.active .st{color:#cfe2ff}
.ch-item{display:flex;align-items:center;gap:.3em;padding:.3em .6em .3em 1.2em;border-radius:8px;font-size:.92em}
.ch-item:hover{background:#23262d}
.ch-item a{flex:1}
.ch-del{background:transparent;border:none;color:#9aa3af;cursor:pointer;padding:.1em .35em;font-size:.9em;border-radius:6px}
.ch-del:hover{background:#4a2323;color:#ff9a9a}
.meter{background:#e8ebef;border-radius:6px;height:10px;margin:.3em 0;overflow:hidden}
.meter>div{background:#2e6fdb;height:100%}
.usage{font-size:.9em;color:#444}
#nhToast{position:fixed;top:14px;right:14px;z-index:10000;background:#1e7e34;color:#fff;padding:.6em 1.1em;border-radius:8px;box-shadow:0 4px 16px rgba(0,0,0,.3);opacity:0;transform:translateY(-6px);transition:opacity .25s,transform .25s;pointer-events:none;max-width:80vw}
#nhToast.show{opacity:1;transform:none}
.muted{color:#777;font-size:.88em}
.side-foot{margin-top:1.5em;padding:.6em .4em;border-top:1px solid #2a2e36;font-size:.85em;color:#9aa3af}
.main{flex:1;padding:1.2em 1.6em;max-width:1000px}
textarea{width:100%} input[type=text]{width:100%}
.card{background:#fff;border:1px solid #dde1e6;border-radius:10px;padding:1em 1.2em;margin:1em 0;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.warn{border-color:#c33;background:#fff5f5}
pre{white-space:pre-wrap;background:#f7f7f7;padding:1em;border-radius:8px}
button{padding:.45em 1.1em;border:1px solid #2e6fdb;background:#2e6fdb;color:#fff;border-radius:8px;cursor:pointer}
button:hover{background:#255cb8}
button:disabled{opacity:.55;cursor:wait}
button:disabled:hover{background:#2e6fdb}
.copy-wrap{position:relative}
.copy-btn{position:absolute;top:.45em;right:.45em;padding:.15em .7em;font-size:.8em;opacity:.85;z-index:2}
.copy-btn:hover{opacity:1}
.side-toggle{float:right;background:transparent;border:1px solid #3a3f47;color:#dfe3e8;padding:.05em .5em;font-size:.85rem;border-radius:6px}
.layout.side-collapsed .sidebar{width:52px;flex:0 0 52px;padding:1em .35em;overflow-x:hidden}
.layout.side-collapsed .sidebar .side-sec,
.layout.side-collapsed .sidebar .ws-item,
.layout.side-collapsed .sidebar .ch-item,
.layout.side-collapsed .sidebar .side-foot{display:none}
.layout.side-collapsed .brand{font-size:0;padding:.2em 0 .6em;text-align:center}
.layout.side-collapsed .side-toggle{float:none}
form.act{margin-top:.9em}
form.act button{padding:.32em .95em}
form.act span{display:block;margin-top:.3em;color:#444;font-size:.92em;line-height:1.55}
.switch{position:relative;display:inline-block;width:46px;height:26px;vertical-align:middle;margin-right:.5em}
.switch input{opacity:0;width:0;height:0}
.switch .sl{position:absolute;inset:0;background:#bbb;border-radius:999px;transition:.2s;cursor:pointer}
.switch .sl:before{content:'';position:absolute;width:20px;height:20px;left:3px;top:3px;background:#fff;border-radius:50%;transition:.2s}
.switch input:checked + .sl{background:#2e6fdb}
.switch input:checked + .sl:before{transform:translateX(20px)}
.row{margin:.5em 0}
.slim-row{background:#eaf1fd;border:1px solid #2e6fdb;border-radius:8px;padding:.55em .8em}
.slim-row label{font-weight:700;font-size:1.05em;cursor:pointer}
.slim-row input[type=checkbox]{width:1.25em;height:1.25em;vertical-align:-.2em;accent-color:#2e6fdb;margin-right:.35em}
summary{cursor:pointer;font-weight:600}
.steps{color:#555}
h1{margin-top:.2em}
@media (max-width:820px){
  .layout{flex-direction:column;min-height:auto}
  .sidebar{width:100%;flex:none;position:static;height:auto;overflow:visible;padding:.7em .8em}
  .brand{padding-bottom:.3em}
  .side-sec{margin:.6em .4em .2em}
  .ws-item{display:inline-block;margin:.15em .2em;background:#23262d}
  .ws-item.active{background:#2e6fdb}
  .ch-item{padding-left:.6em}
  .side-foot{margin-top:.8em}
  .main{padding:.8em .7em;max-width:100%}
  .card{padding:.8em .8em;margin:.7em 0}
  h1{font-size:1.45em}
  h2{font-size:1.2em}
  input,textarea,select{font-size:16px}
  button{max-width:100%}
  pre{padding:.7em;font-size:.92em}
  .steps{font-size:.9em}
}
"""
