"""Bundled, offline UI of the private workspace."""

from . import case_view, growth_view

HTML = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>飞书助理工作台</title><link rel="stylesheet" href="/style.css"><script defer src="/ui.js"></script></head>
<body><header id="top"></header><div role="alert" id="error"></div><main id="app">正在连接本机助理…</main><div id="overlay"></div><div id="msg" role="status"></div></body></html>'''

CSS = r'''
*{box-sizing:border-box}body{margin:0;background:#f5f6f9;color:#1b2334;font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;--v:#4f46d4;--line:#e5e8ef;--muted:#697185;--soft:#f0efff}h1,h2,h3,p{margin:0}h1{font-size:26px;line-height:1.35;letter-spacing:-.6px}h2{font-size:20px;line-height:1.45}h3{font-size:15px}small,.small{color:var(--muted);font-size:12px}b,strong,h1,h2,h3{font-weight:600}button,input,textarea{font:inherit;color:inherit}button{display:inline-flex;gap:7px;justify-content:center;align-items:center;border:0;background:none;padding:8px 12px;cursor:pointer;border-radius:8px;transition:background .13s;line-height:1.45}button:hover{background:#eceff6}button:focus-visible{outline:3px solid #a5acff;outline-offset:2px}button svg,svg{flex-shrink:0;vertical-align:middle}.flex,.row,header,.brand,nav,.bar,.tools,.pills{display:flex;align-items:center;gap:10px}.row{justify-content:space-between;flex-wrap:wrap}.grow{flex:1;min-width:0}.main{background:var(--v);color:white;font-weight:500;box-shadow:0 1px 2px #3e339f1f}.main:hover{background:#3e36bd}.ghost{background:white;border:1px solid #dce0e9}.link{padding:6px 4px;color:var(--v);font-size:13px}.mini{padding:5px 8px;font-size:12px}.dim{color:var(--muted)}.icon{padding:7px}
header{height:68px;background:white;border-bottom:1px solid var(--line);justify-content:space-between;padding:0 4vw;gap:28px}.brand{font-size:18px;white-space:nowrap;letter-spacing:-.5px}.logo{display:inline-grid;place-items:center;background:#4f46d4;color:white;width:33px;height:33px;border-radius:10px;box-shadow:inset 0 1px 1px #fff5}.brand b{font-weight:650}nav{height:100%;gap:8px;margin-right:auto}nav button{border-radius:0;height:100%;font-weight:500;position:relative;color:#596279}nav button:hover{background:#fafaff}nav .on{color:var(--v)}nav .on:after{position:absolute;bottom:0;left:8px;right:8px;height:3px;background:var(--v);content:'';border-radius:5px 5px 0 0}.demo{font-size:12px;display:flex;align-items:center;color:#657083;gap:6px}.demo:before{content:'';width:6px;height:6px;border-radius:50%;background:#1f9471}.pill,.badge{display:inline-flex;align-items:center;gap:5px;border-radius:6px;background:#eef1f5;color:#596279;font-size:12px;padding:3px 8px;white-space:nowrap}.badge:before{width:6px;height:6px;border-radius:50%;background:currentColor;content:''}.s0{background:#fff1db;color:#9e5806}.s1{background:#ebf2ff;color:#2e5eb0}.s2{background:#e5f6ee;color:#117354}
main{max-width:1250px;margin:auto;padding:30px 32px 104px}.heading{margin-bottom:20px}.heading .dim{font-size:13px;margin-top:6px}.heading .main{padding:10px 18px}.pane{border:1px solid #dfe3ed;background:white;border-radius:17px;box-shadow:0 3px 12px #1f304006}.inbox{display:grid;grid-template-columns:33% minmax(0,1fr);overflow:hidden;min-height:580px}aside{padding:18px 14px;border-right:1px solid var(--line);background:#fcfcfe}.search{display:flex;gap:9px;align-items:center;background:white;border:1px solid var(--line);padding:8px 12px;color:#788295;border-radius:9px;margin:0 5px 14px}.search input{font-size:13px;min-width:0;width:100%;border:0;outline:0;background:none}.search:focus-within,.compose:focus-within{border-color:#9893ef;box-shadow:0 0 0 3px #f2f0ff}.group{font-size:12px;color:#667086;display:flex;gap:7px;align-items:center;margin:15px 9px 6px;font-weight:500}.group i{background:currentColor;width:6px;height:6px;border-radius:9px}.group span{font-variant-numeric:tabular-nums;color:#9199a8}.entry{display:flex;text-align:left;padding:14px 11px;gap:11px;width:100%;border:1px solid transparent;justify-content:flex-start;border-radius:10px;align-items:flex-start}.entry.selected{background:#f0efff;border-color:#dcd9ff}.entry.selected b{color:#3e37b0}.entry b{display:block;font-size:14px}.entry small{color:#747e91;display:block;margin-top:4px;text-overflow:ellipsis;overflow:hidden;white-space:nowrap}.entry time{font-size:11px;color:#737c90;white-space:nowrap;margin-top:2px}.ico{display:inline-grid;place-items:center;width:32px;height:32px;border-radius:9px;flex-shrink:0}.violet{background:#eeecff;color:var(--v)}.green{background:#e2f6ee;color:#148064}.amber{background:#fdf0dc;color:#b0711d}.blue{background:#e8f1ff;color:#376fcb}
.detail{padding:28px 34px 24px;min-width:0;display:flex;flex-direction:column;gap:20px;overflow-wrap:anywhere}.meta{font-size:12px;color:var(--muted);gap:12px;display:flex;align-items:center;flex-wrap:wrap}.meta .flex{gap:5px}.detail h2{margin:11px 0 3px;font-size:23px;letter-spacing:-.3px}.note{padding:18px 20px;border:1px solid #e2e1f9;background:#f8f8ff;border-radius:13px}.note h3{margin:0 0 7px;display:flex;gap:8px;align-items:center}.note h3 svg{color:var(--v)}.note p{color:#46516b;line-height:1.8;margin:6px 0 0}.tools,.pills{flex-wrap:wrap;gap:8px}.tools{margin-top:15px}.tools button{font-size:13px}.journal{margin-bottom:4px}.journal h3{font-size:14px;margin-bottom:12px}.ev{display:flex;align-items:flex-start;gap:14px;position:relative;font-size:13px;line-height:1.65;color:#4d586d;padding:0 0 13px}.ev:last-child{padding-bottom:0}.ev i{width:8px;height:8px;flex-shrink:0;position:relative;margin-top:7px;border-radius:50%;background:#ccd3e3}.ev:first-of-type i{background:#6258de;box-shadow:0 0 0 4px #f0efff}.ev:not(:last-child):before{content:'';width:1px;position:absolute;background:#dee2ec;top:15px;left:3.5px;bottom:-7px}.ev time{white-space:nowrap;flex-shrink:0;font-size:12px;color:#788398;min-width:37px;line-height:22px;font-variant-numeric:tabular-nums}.composer{margin-top:auto}.compose{display:flex;align-items:center;gap:8px;border:1px solid #d7dce8;border-radius:13px;background:white;padding:9px 10px 9px 15px;box-shadow:0 2px 5px #19234a08}.compose input{flex:1;width:100%;min-width:0;outline:none;border:0}.compose .main{width:34px;height:34px;padding:0;border-radius:9px;flex-shrink:0}.compose input::placeholder,.search input::placeholder{color:#8a92a3}.pills{margin-top:10px}.pills button{font-size:12px;color:#556076;padding:5px 9px;background:#f6f7fa;border:1px solid #e9ebf2}.pills button:hover{background:#eaeaff}.reply{border-left:3px solid var(--v);padding:5px 12px;margin-bottom:15px;color:#3b4360;white-space:pre-line}.reply .tools{margin-top:9px}

.board{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(245px,100%),1fr));gap:17px;align-items:start}.lane{padding:13px;background:#e9ecf2;border-radius:14px;min-height:385px}.lane .row{padding:3px 5px 15px}.ticket{padding:18px;text-align:left;display:block;width:100%;margin-bottom:11px;line-height:1.6;border-radius:12px}.ticket:hover{background:#fff;border-color:#a6a0df;box-shadow:0 5px 12px #19114b0d}.ticket p{font-size:13px;margin:11px 0 14px;min-height:40px;color:#52607a}.ticket .row{padding:0}.ticket strong{font-size:15px;min-width:0;overflow-wrap:anywhere}.methods{max-width:810px;margin:0 auto}.chat{padding:12px 0 0}.chat .compose{padding:13px 14px 13px 19px}.chat .composer{margin-top:26px}.chat h1{font-size:28px}.bubble{margin-top:20px;padding:22px 24px;line-height:1.8;overflow-wrap:anywhere}.bubble.user{padding:11px 16px;width:fit-content;background:#e7e6fc;color:#3d357f;margin-left:auto;max-width:92%;border:0}.bubble .reply{margin:0;border:0;padding:0}.textrow{display:flex;justify-content:flex-start;width:100%;border-top:1px solid #eceef4;border-radius:0;padding:13px 2px;text-align:left;gap:13px}.textrow:first-of-type{margin-top:13px}.textrow b{display:block}.textrow span{display:block;color:#626e85;font-size:13px}.textrow:hover{background:#f8f8ff}.chat .tools{margin-top:10px}.method{padding:24px;margin-bottom:14px}.method h2{margin:9px 0 4px}.method p{margin:6px 0 12px;color:#52607a}.shade{position:fixed;z-index:20;inset:0;background:#18223e40;display:flex;justify-content:flex-end}.sheet{width:min(680px,100%);height:100%;background:white;overflow-y:auto}.sheet .detail{min-height:min(620px,90vh)}.sheet>.row{padding:18px 28px;border-bottom:1px solid var(--line)}.modal{align-self:center;margin:auto;max-height:90vh;width:min(500px,95%);padding:24px;overflow:auto}.modal .dim{margin:12px 0}.modal textarea{width:100%;border-radius:10px;min-height:90px;border:1px solid #dbe1ec;padding:13px;resize:vertical}.empty{padding:26px;text-align:center;color:#7d8799;font-size:13px}table{width:100%;border-collapse:collapse;margin:15px 0;font-size:13px}td,th{text-align:right;border-bottom:1px solid var(--line);padding:8px}td:first-child,th:first-child{text-align:left}.toast{position:fixed;bottom:85px;left:50%;transform:translateX(-50%);box-shadow:0 3px 20px #15193622;background:#19243b;color:white;padding:10px 17px;border-radius:11px;font-size:13px;z-index:30;text-align:center;max-width:94%;width:max-content}.back{display:none}
@media(max-width:900px){header{gap:15px;padding:0 20px}main{padding:23px 18px 92px}.inbox{grid-template-columns:36% minmax(0,1fr)}.detail{padding:23px 22px}.entry time{display:none}.board{gap:10px}.lane{padding:8px}.ticket{padding:14px}.entry{gap:7px}.demo{font-size:11px}}
@media(max-width:700px){header{padding:0 14px;gap:12px;height:58px}.brand{font-size:16px}.brand b,nav svg,.demo:before{display:none}.logo{width:30px;height:30px}nav{gap:0}nav button{padding:0 8px;font-size:13px}.demo{font-size:11px}.demo span{display:none}header>.flex{gap:3px}main{padding:21px 12px 87px}.heading{gap:8px;margin:0 5px 16px}.heading h1,.chat h1{font-size:21px}.heading .main{font-size:13px;padding:9px 12px}.heading .dim{font-size:12px}.inbox,.board{display:block}.inbox{min-height:0}aside{border:0;padding:14px 11px 18px}.entry{padding:14px 11px}.entry time{display:block}.detail{padding:18px;gap:18px}.detail h2{font-size:20px}.inbox:not(.opened) .detail,.inbox.opened aside{display:none}.back{display:flex;justify-content:flex-start;font-size:13px;padding:0;color:var(--v);width:max-content}.note{padding:15px}.tools button{font-size:13px}.lane{min-height:0;margin-bottom:16px;padding:12px}.ticket p{min-height:0}.bar{bottom:12px;gap:2px}.bar button{padding:7px 9px}.bar .arrow{padding:6px}.bubble{padding:17px}.composer input{font-size:14px}.meta{gap:8px}.sheet>.row{padding:12px 17px}.method{padding:17px}.note p{font-size:14px}.modal{padding:18px}}

.route-log{padding:12px 18px;margin:0 0 16px}.route-log summary{cursor:pointer;color:var(--accent);font-weight:600}.route-log .row{gap:12px;flex-wrap:wrap;padding:7px 0;border-top:1px solid var(--line)}
#error:not(:empty){padding:13px;text-align:center;background:#fff0dd}
.library .method p{white-space:pre-wrap}.library .method .row,.library>.row{flex-wrap:wrap;gap:8px}.library .method h3{margin:16px 0 8px}details.pane summary{cursor:pointer;font-weight:600}.detail>.pane{margin:12px 0}
.method,.modal,.note,.ticket,.entry{overflow-wrap:anywhere}
#folderError:not(:empty){color:#963e15;background:#fff5e7;margin:12px 0;padding:12px;border-radius:10px}
.entry b{overflow:hidden;display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:2}
.entry time{font-size:12px}.modal .note,.note p,.toast{white-space:pre-wrap}.modal textarea,.modal input,#lookup{margin:15px 0}
.inbox aside{max-height:calc(100vh - 208px);overflow:auto;min-height:550px}.compose+.small{margin-top:8px}
.note .tools:empty{display:none}.methods .pane,.methods .note{margin-top:13px}.modal pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f7f8fb;padding:13px}
@media(max-width:760px){header{gap:6px;padding:0 7px}nav{gap:0}nav button{font-size:12px;padding:0 6px}.demo,.brand b,nav svg{display:none}.inbox aside{max-height:none;min-height:0}.heading .tools{margin-top:4px}}
.settings{display:grid;grid-template-columns:minmax(300px,2fr) minmax(400px,3fr);gap:22px;align-items:start}
.settings .pane,.reconnect{padding:24px;margin-bottom:20px}
.folders h3{margin:22px 0 10px}.folders .tools{margin:12px 0;flex-wrap:wrap}
.folders .diagnosis span,.folders .diagnosis b,.settings .pane{min-width:0;overflow-wrap:anywhere}
.folders input,.folders textarea{display:block;width:100%;border:1px solid #ccd2e3;border-radius:10px;padding:12px}
.sourceChoice{display:flex;gap:10px;align-items:center;padding:10px;background:#f4f6fc;margin:8px 0;border-radius:9px;overflow-wrap:anywhere}
.folders input[type=checkbox]{width:18px;height:18px;flex:none}.folders label:not(.sourceChoice){display:block;margin:13px 0}
.folders label input,.folders select{margin-top:5px}.folders select{width:100%;padding:10px;border-radius:10px;border:1px solid #ccd2e3}
#hits,#tested,.folders small{overflow-wrap:anywhere}#sourceSearch textarea{min-height:95px}
.folders #excerpt{height:38vh;white-space:pre-wrap}.folders .compose input{margin:0}
.settings h3{font-size:17px;margin-bottom:12px}
.settings p,.reconnect p{margin:7px 0 12px;line-height:1.65}
.access,.diagnosis{padding:15px 0;border-top:1px solid var(--line)}
.access{display:flex;align-items:center;gap:24px;justify-content:space-between}
.access p,.diagnosis small,.settings .dim{display:block;font-size:13px;color:#596882;margin:4px 0 0}
.access button[role=switch]{border:1px solid #d3dae5;border-radius:26px;padding:6px 13px;white-space:nowrap;color:#53617a;background:white;font-weight:500;flex:none}
.access [role=switch] i{display:inline-block;width:27px;background:#b3bdcd;border-radius:16px;padding:3px;vertical-align:middle;margin-right:5px}
.access [role=switch] i:before{content:"";display:block;width:11px;height:11px;background:white;border-radius:50%}
.access [aria-checked=true] i{background:#168066}.access [aria-checked=true] i:before{margin-left:auto}
.access .confirm{display:inline;padding:0 5px;height:auto;color:#5142bf;font-size:12px;border:0}
.access .caution{color:#9b5204}.settings summary{cursor:pointer;color:#544895}
.checkline{background:#eff5fb;margin-bottom:10px;padding:12px;border-radius:10px;font-size:13px;line-height:1.8}
.access button[aria-checked=true],.good{color:#08684e;background:#e4f7ed;border-color:#c1ead6}
.warn{background:#fff3db;color:#8e5100}
.good,.warn{padding:3px 9px;border-radius:14px;font-size:12px}
.choices{display:flex;gap:6px;flex-wrap:wrap}
.settings .choices button{padding:7px 10px}
.settings .main{margin-top:10px}.settings .choices .main{margin:0}
.entry small{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}.entry .grow{min-width:0}
.s3,.archived,.limited{background:#edf0f6;color:#546178}.detail h2,.ticket small,.origin,.private,.meta{overflow-wrap:anywhere}.meta{flex-wrap:wrap}
.origin,.limited,.private{margin-top:10px;font-size:13px;border-radius:10px}.limited,.private{padding:10px 14px}
.origin a{font-weight:600;color:#5142c7;text-decoration:none}.origin a:hover{text-decoration:underline}.origin summary{cursor:pointer;color:#485573;margin-top:7px}
.private,.origin p{white-space:pre-wrap;background:#f5f7fa;line-height:1.85}.origin p{padding:14px}
.s4{background:#e6f3f1;color:#125f57}
.shortcuts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
.shortcuts button{display:block;white-space:normal;overflow-wrap:anywhere;min-width:0;text-align:left;background:white;border:1px solid #e2e6ef;border-radius:12px;padding:11px 13px;color:#253450;font-size:14px}
.shortcuts button:hover{background:#f8f8ff;border-color:#a39ce4}
.shortcuts small{display:block;margin-top:4px;font-size:12px;line-height:1.5;color:#596882;white-space:normal}
.quick{border-top:1px solid #dfdef2;padding-top:12px;margin-top:13px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.quick small{flex:1 1 165px;color:#53617e;line-height:1.6}
.model-choice{display:block;margin:18px 0;font-weight:600}
.model-choice select{display:block;color:#253450;background:#fff;border:1px solid #cfd6e3;border-radius:9px;padding:10px;width:100%;margin-top:7px;font:inherit;font-weight:400}
.archive summary{cursor:pointer;padding:10px 8px;color:#256760;font-size:13px}
.resume{padding:16px;background:#f2f8ff;border:1px solid #d5e6fb;border-radius:13px;line-height:1.7}
.resume p,.inputs p{font-size:14px;margin:7px 0 12px}.resume h3{color:#234978}
.inputs,.channel{overflow-wrap:anywhere;min-width:0}
.inputs .pair{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px}
.inputs label{display:block;margin:10px 0;font-size:13px;font-weight:600}
.inputs input:not([type=checkbox]),.inputs select,.inputs textarea{font:inherit;font-weight:400;display:block;box-sizing:border-box;width:100%;min-width:0;padding:9px;color:#233953;background:white;border:1px solid #ccd6e5;border-radius:8px;margin-top:5px}
.inputs input[type=checkbox]{width:auto;margin-right:6px;vertical-align:middle}
.inputs textarea{min-height:86px}.inputs [hidden]{display:none!important}
.inputs [role=alert]{font-size:14px;color:#a0460e}.inputs .note{white-space:pre-wrap;line-height:1.75}
.channel .row{flex-wrap:wrap}.channel small{display:block;color:#53617e;margin:3px 0 12px}
.reconnect{max-width:560px;margin:10vh auto}
@media(max-width:1020px){header{gap:10px;padding:0 12px}nav{gap:1px}nav button{padding:0 8px}.demo{display:none}}
@media(max-width:820px){.settings{display:block}.settings .pane{padding:18px}.brand b,nav svg{display:none}}
@media(max-width:580px){header{flex-wrap:wrap;height:auto;padding:8px 12px}header nav{order:3;flex-basis:100%;justify-content:space-between;height:39px;overflow:auto}header nav button{font-size:12px;padding:0 3px;white-space:nowrap}.access{gap:12px}.access button{padding:5px 9px}}
'''

JS = r'''const $=s=>document.querySelector(s),esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;')
const paths={settings:"M3 7h4m4 0h10M3 17h10m4 0h4M7 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0m6 10a2 2 0 1 0 4 0 2 2 0 1 0-4 0",spark:"M12 3c0 5-4 9-9 9 5 0 9 4 9 9 0-5 4-9 9-9-5 0-9-4-9-9Z M19 2v5m-2.5-2.5h5",tray:"m3 13 3-9h12l3 9v6H3Zm0 0h5l2 3h4l2-3h5",book:"M5 4h14v16H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM7 4v16m4-11h5m-5 4h3",reset:"M4 4v6h6M4 10a8 8 0 1 1 2 8",plus:"M12 5v14M5 12h14",left:"m15 6-6 6 6 6",right:"m9 6 6 6-6 6",search:"M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6",sheet:"M5 3h10l4 4v14H5Zm9 0v6h5M8 13h8m-8 4h8m-4-4v4",time:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l4 2",chat:"M4 4h16v13h-9l-6 4v-4H3V4Zm4 6h8",go:"M12 20V4m-7 7 7-7 7 7",chart:"M4 4v16h16M8 15v-4m5 4V5m5 10V8",check:"m4 12 5 5L20 6",close:"M5 5l14 14M19 5 5 19",pause:"M9 5v14m6-14v14"}
const ic=(n,size=17)=>`<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="${paths[n]}"/></svg>`
const b=(label,act,cls='ghost',icon='',title='')=>`<button type="button" class="${cls}" data-do="${esc(act)}" ${title?`title="${title}" aria-label="${title}"`:''}>${icon?ic(icon):''}${esc(label)}</button>`

const token=location.hash.slice(1)||sessionStorage.getItem('workspace')
history.replaceState(null,'','/')
if(token)sessionStorage.setItem('workspace',token)
const groups=['需要我','跟进中','已完成','已取消','已处理']
let page=1,tier='all'
let state, selected, view='inbox',search='',lib,opened=false,popup=null,busy=false,timer,alertText='',stamp=0
const array=()=>[...state.entries,...state.tips,...state.methods]
const current=()=>array().find(x=>x.key===selected)
let locked=false, origins={}, generation=0, checkedAt=0, loading=false, expiry, health=null
const origin=t=>t?.binding&&origins[t.key]?.binding===t.binding?origins[t.key]:null
const titleOf=t=>t.alias||origin(t)?.title||t.title
const sourceOf=t=>(/^T[0-9]+$/.test(t.key)?'#'+t.key.slice(1)+' · ':'')+(origin(t)?.group||t.source)
function paintDialogTitle(){
 const node=$('#card-title'),item=popup?.item
 if(node&&item)node.textContent=titleOf(item)+' · '+item.time
}
function paintSources(){
 paintDialogTitle()
 if(!state||!['inbox','board'].includes(view))return
 const edit=document.activeElement, id=edit?.id==='filter'?'#filter':edit?.matches('#talk input')?'#talk input':null
 const query=$('#caseQuery input')?.value, focus=edit?.matches('#caseQuery input')
 const talk=$('#talk input')?.value, scroll=$('aside')?.scrollTop, start=edit?.selectionStart,end=edit?.selectionEnd
 render()
 if(query&&$('#caseQuery input'))$('#caseQuery input').value=query
 if(focus&&$('#caseQuery input')){$('#caseQuery input').focus();$('#caseQuery input').setSelectionRange(start,end)}
 if(talk&&$('#talk input'))$('#talk input').value=talk
 if(scroll&&$('aside'))$('aside').scrollTop=scroll
 if(id&&$(id)){$(id).focus({preventScroll:true});$(id).setSelectionRange(start,end)}
}
function clearSources(){
 generation++;clearTimeout(expiry);origins={};checkedAt=0;loading=false;paintDialogTitle()
}
async function verifySources(force=false){
 if(!state||!['inbox','board'].includes(view)||document.hidden||loading)return
 const tasks=state.entries.filter(t=>t.binding)
 if(!tasks.length){clearSources();return}
 if(!force&&Date.now()-checkedAt<60000)return
 const id=++generation, keys=tasks.map(t=>t.key)
 loading=true
 const next={}
 try{
  while(keys.length){
   const rows=await api('sources',{keys:keys.splice(0,40).join(',')})
   if(generation!==id)return
   Object.assign(next,rows)
  }
  if(generation===id)origins=next
 }catch{if(generation===id)origins={}}
 finally{
  if(generation===id){
   loading=false;checkedAt=Date.now()
   clearTimeout(expiry)
   expiry=setTimeout(()=>{clearSources();paintSources();verifySources()},75000)
   paintSources()
  }
 }
}
const group=n=>state.entries.filter(x=>x.group===n&&(/^#\d+$/.test(search.trim())?x.key==='T'+search.trim().slice(1):(titleOf(x)+x.summary+sourceOf(x)+(origin(x)?.title||'')+(x.note||'')+x.label).toLowerCase().includes(search.toLowerCase())))
const badge=t=>`<span class="badge s${t.group}">${esc(t.handled?'已收起 · '+t.label:t.label)}</span>`
const ico=t=>`<span class="ico ${['amber','violet','green','archived','green'][t.group]}">${ic(t.group===2||t.handled?'check':t.key.startsWith('F')?'time':'sheet')}</span>`
function toast(msg){clearTimeout(timer);$('#msg').textContent=msg;$('#msg').className='toast';timer=setTimeout(()=>{$('#msg').textContent='';$('#msg').className=''},5000)}
async function api(action,fields={}){
 const r=await fetch('/api',{method:'POST',headers:{'Content-Type':'application/json','Authorization':'Bearer '+token},body:JSON.stringify({action,...fields})})
 if(r.status===403)throw Error('会话已失效，请从本机重新打开「飞书助理工作台」。')
 if(action==='file'&&r.ok)return r.blob()
 const ans=await r.json()
 if(!r.ok)throw Error(ans.error||'请求未完成')
 return ans
}
const syncActions={
 upload:['KM 上传与采集','暂停后保留下载，停止新上传、经验提交和远程采集。恢复后会继续处理本机待传内容。'],
 sync:['KM 同步','暂停后下载和上传均停止，远端知识暂时无法在本机查阅或参考。恢复后按原范围同步。']
}
const permissions={
 query:['向公司知识库发送检索词','本人私聊检索时会向公司知识服务发送整理后的问题文本。关闭仍可使用本地缓存。','需要同时允许 AI 参考。独立于个人 KM 上传开关。'],
 mining:['从本人问答提炼候选','符合条件的个人问答会交给公司模型，候选自动提交个人 KM 待审核。不包含群聊。','可能处理近期记录和待传候选。关闭后停止后续提炼和自动上报。'],
 digest:['提炼 KM 指定的链接','允许领取个人 KM 的链接任务，以本人权限读取网页或飞书文档，正文交给公司模型。','提炼的候选将回传 KM 待审核。'],
 receive:['接收飞书消息','按现有飞书授权接收消息和控制指令。关闭时同时暂停自动回复，仍需验证账号和本人会话。','恢复后可能扫描最近的消息，不会自动开启发送。'],
 execute:['执行任务','在独立任务目录处理任务。需求与必要资料会送给已配置的模型。','对之后启动的任务生效，包括已获批准的飞书任务。关闭后请另行核对运行中的工作。'],
 reuse:['AI 参考知识与经验','仅在本人会话中按范围参考。关闭后仍可在这里查阅本人 KM。','允许把相关资料交给已配置的模型。仅供参考的内容仍受引用限制。'],
 send:['以本人身份自动回复','允许通过飞书发出回复、提醒与交付摘要。关闭后仍可执行已授权的本机任务。','将以你的飞书身份发信。请先核对账号、消息范围和历史待处理事项。'],
 attachments:['飞书文件外发','仅在发送已开启时允许回传经核对的文件，本机预览不受影响。','允许通过飞书把任务文件交付到获准的会话。'],
 submit:['提交个人经验到 KM','仅限本人逐条选择的候选，不会自动共享到团队。此项不改变原有 KM 同步设置。','提交后仍须确认。关闭将取消尚未提交的工作台候选。']
}
function recovery(stage){
 if(stage==='login')locked=true
 const guides={
  unavailable:['暂时无法核对账号','当前记录保持锁定，请检查网络和飞书客户端。连接恢复后重新检查原登录账号。'],
  login:['需要重新连接飞书','在安装包中打开「连接与修复」，使用原账号完成登录。请勿发送凭证或登录截图。'],
  chat:['正在确认本人私聊','首次连接需要一点时间。如果一直停在这里，请检查本人私聊读取权限，再在安装包中选择修复。'],
  conflict:['账号或版本不匹配','已锁定本机记录。请用原账号登录并重新打开工作台。更换使用者需要独立的系统账号。'],
  ready:['会话需要重新连接','请关闭当前标签页，重新打开飞书助理工作台。'],
  offline:['连接已断开','升级或服务重启后，请重新打开飞书助理工作台。仍打不开时，请运行安装包中的连接检查。']
 }
 const [title,hint]=guides[stage]||guides.offline
 clearSources();health=null;state=null;lib=null;selected=null;search='';hide();$('#top').textContent='我的助理';$('#error').textContent=''
 $('#msg').textContent=''
 $('#app').innerHTML='<section class="pane reconnect"><h1>'+title+'</h1><p>'+hint+'</p>'+b('重新检查','refresh','main')+'</section>'
}
const modelRoles={replier:'飞书回复',worker:'任务执行'}
function folderCard(){
 return `<div class="pane channel"><h3>工作区与资料区</h3><p class="dim">新任务在哪里完成？哪些资料可以查阅？</p><div class="tools">${b('管理文件夹','places','main','settings')}${b('帮我找业务资料','lookupSources')}</div></div>`
}
function sheet(title,html){
 $('#overlay').innerHTML=`<div class="shade"><div class="modal pane folders" role="dialog" aria-modal="true"><div class="row"><h2>${esc(title)}</h2>${b('','close','icon','close','关闭')}</div>${html}</div></div>`
}
async function folderHome(data,focus){
 const d=data||await api('places',{op:'info'})
 popup={op:'places',d}
 sheet('工作区与资料区',`<h3>工作区 · 本机任务</h3><p class="private">${esc(d.work)}</p>
 <small>新建的工作台任务会在这里各用一个文件夹。已有任务继续使用原位置。飞书原会话的交付目录保持独立。</small>
 <div class="tools">${b('更改工作区','chooseFolder:work')}${d.custom?b('恢复默认位置','removeFolder:work','link'):''}</div>
 <h3 id="sourceTitle">资料区 · ${d.sources.length} 个只读文件夹</h3>
 <p>按文件名查找和预览。标有「逐层浏览」的位置可以进入子文件夹。只在你选好片段、确认派活后才交给模型。不会自动扫描子目录、修改原件或上传 KM。</p>
 ${d.sources.map((s,i)=>`<div class="diagnosis"><b>${esc(s.label)}${s.tree?' · 逐层浏览':''}</b><div class="tools">${b('浏览与查找','browse:'+i)}${b(s.suggest?'关闭派活时查找':'派活时帮我找','suggestSource:'+i)}${b('撤销访问','removeFolder:'+i,'link')}</div></div>`).join('')}
 <div class="tools">${b('添加资料文件夹','chooseFolder:add','main','plus')}${d.sources.length?b('按任务找资料','lookupSources'):''}</div>`)
 if(focus)$('#sourceTitle').scrollIntoView({block:'center'})
}
function chooseFolder(kind,path){
 const d=popup.d,work=kind==='work'
 popup={op:'placeEdit',kind,d}
 sheet(work?'更改工作区':'添加资料文件夹',`<p>${work?'新任务会保存在「飞书助理任务」中，已有任务不搬动。':'直接选择文稿、桌面、下载或个人主目录，逐层查找已有资料。只想开放一个文件夹，可选择业务子文件夹或使用推荐位置。'}</p>
 <div class="tools">${d.picker?b('从访达选择','pickFolder','main'):''}${b('使用推荐位置','suggestFolder',d.picker?'':'main')}</div>
 ${!work?'<div class="tools">'+[['文稿','Documents'],['桌面','Desktop'],['下载','Downloads'],['个人主目录','home']].map(([t,k])=>b(t,'topFolder:'+k)).join('')+(d.drives?b('D 盘','topFolder:drive'):'')+'</div>':''}
 <label>文件夹位置<input id="folderPath" maxlength="1024" placeholder="例如 ~/Documents/业务资料" value="${esc(path??(work?'~/FeishuAssistant':''))}"></label>
 <small>支持本人文稿、桌面、下载、FeishuAssistant 或 feishu-work。${d.picker?'也可粘贴访达中的路径。':'请填写 Ubuntu 用户目录中的路径。'}${!work&&d.drives?'也可填本机 NTFS 数据盘根目录，例如 D:\\。':''}</small>
 <div role="alert" id="folderError"></div>
 <div class="tools">${b('核对位置','reviewFolder','main')}${b('返回','places','link')}</div>`)
}
async function reviewFolder(path){
 const pending=popup,{kind,d}=pending
 const input=$('#folderPath')
 input.value=path
 input.readOnly=true
 try{
  if(!path.trim())throw Error('请选择文件夹，或使用推荐位置。')
  const plan=await api('places',{op:'plan',kind,path,version:d.version})
  if(popup!==pending)return
  const work=kind==='work'
  const title=work?'核对新任务位置':plan.tree?'将这里设为只读资料区？':plan.create?'新建专用资料文件夹':'只读使用这个文件夹'
  const note=work?'保留原有任务的位置。':plan.tree?'按需查看文件名和预览小型文本。跳过隐藏目录、链接和任务区。只有你选择片段并确认派活后才发给模型。':(plan.create?'新文件夹是空的，请将要查阅的资料放进去。':'仅可查看本层支持的文本文件。')+'浏览不会把文件发给模型。'
  popup={op:'placeConfirm',d,kind,changes:{op:kind,path,proof:plan.proof}}
  sheet(title,`<p>${esc(plan.reason)}</p><p class="private">${esc(plan.label)}</p>
    <p>${esc(note)}</p><div role="alert" id="folderError"></div>
    <div class="tools">${b('重新选择','editFolder')}${b(plan.create?(work?'确认创建并使用':'确认创建并只读授权'):(work?'确认使用':'确认只读授权'),'saveFolder','main')}</div>`)
 }catch(err){
  if(popup===pending){input.readOnly=false;$('#folderError').textContent=err.message}
 }
}
function folderRemove(key,label){
 const d=popup.d
 popup={op:'placeConfirm',d,changes:{op:'remove',key}}
 sheet(key==='work'?'恢复默认工作区':'撤销资料访问',`<p class="private">${esc(label)}</p><p>保留原文件和已有交付。已提交给模型的内容无法撤回。</p><div role="alert" id="folderError"></div><div class="tools">${b('取消','places')}${b('本人确认','saveFolder','main')}</div>`)
}
async function browseFolder(i,term='',folder=''){
 const previous=popup,d=popup.d,s=d.sources[i]
 const files=await api('places',{op:'list',key:s.key,version:d.version,term,folder})
 if(previous!==popup||document.hidden)return
 popup={op:'browse',d,i,folder,names:files.names,folders:files.folders}
 sheet('查找资料',`<p class="private">${esc(s.label)}${folder?' › '+esc(folder.split('/').join(' › ')):''}</p>
 <small>按名称查当前层。可预览 128 KiB 以内的 UTF-8 文本，支持 TXT、MD、CSV、TSV。</small>
 <form id="findFolder" class="compose"><input name="term" aria-label="查找文件名" placeholder="查找本层文件或文件夹" value="${esc(term)}"><button class="main">查找</button></form>
 ${folder?b('上一级','parentFolder','link'):''}
 ${files.folders.map((name,j)=>`<div class="row diagnosis"><b>${esc(name)}</b>${b('进入','subFolder:'+j)}</div>`).join('')}
 ${files.names.map((name,j)=>`<div class="row diagnosis"><span>${esc(name)}</span>${b('预览','readFolder:'+j)}</div>`).join('')}
 ${files.names.length+files.folders.length?'':'<p>本层没有匹配项。可更换关键词、检查格式或选择其他位置。</p>'}
 ${files.limited?'<p>仅在前 2000 项中显示至多 40 项。请按名称筛选或选择更具体的位置。</p>':''}${b('返回资料区','places:sources','link')}`)
}
async function readFolder(j){
 const previous=popup,{d,i,names,folder}=popup, name=[folder,names[j]].filter(Boolean).join('/'), source=d.sources[i].key
 const file=await api('places',{op:'preview',key:source,version:d.version,name})
 if(previous!==popup)return
 if(document.hidden)return hide()
 popup={op:'excerpt',d,i,source,name,file,folder}
 sheet(name,`<p>${file.truncated?'仅展示前 6000 字。':''}在下方选中要用的文字，最多 1800 字。请先排除个人明细、密钥和敏感内容。</p>
 <textarea readonly id="excerpt" aria-label="只读资料">${esc(file.text)}</textarea>
 <div class="tools">${b('用选中片段派活','useExcerpt','main')}${b('返回','backToFolder')}</div>`)
 $('#excerpt').value=file.text
}
function useExcerpt(){
 if(!state.settings.permissions.execute)return toast('请先在设置中开启执行任务。')
 const {d,source,name,file,draft}=popup, e=$('#excerpt')
 const start=[...e.value.slice(0,e.selectionStart)].length
 const part=e.value.slice(e.selectionStart,e.selectionEnd)
 if(!part.trim()||[...part].length>1800)return toast('请先选中 1 到 1800 字。')
 popup={op:'excerptJob',request:crypto.randomUUID(),fields:{source,name,folderVersion:d.version,
  start:String(start),size:String([...part].length),fingerprint:file.fingerprint,confirm:'本人确认'}}
 sheet('核对本次使用的片段',`<p class="note">${esc(part)}</p><small>普通任务会把选段交给模型。线索数量核查仅在本机复算日汇总，选段需含表头「日期,产品,站点,口径,线索数」，不使用客户明细。仅限此任务和续办，文件变化或撤权后暂停。</small>
 <form id="excerptJob"><textarea name="text" required maxlength="1800" placeholder="你希望我用这段资料做什么？">${esc(draft||'')}</textarea>
 <div class="tools"><button class="main">本人确认并派活</button>${b('取消','close')}</div></form>`)
}

async function openConnections(){
 const c=await api('connections',{op:'info'})
 popup={op:'connections',c}
 sheet('连接与凭据',`<h3>飞书应用</h3><p>App ID　${esc(c.app||'请运行登录检查')}</p>
 <small>${c.office?'由公司托管应用凭据。重新扫码请从安装包打开连接与修复。':'沿用本人飞书登录。App Secret 由飞书连接工具保管，工作台不回显。新机首次配置可填 App ID 和 App Secret。更换应用会改变账号标识，请勿覆盖现有账本。'}</small>
 <h3>公司模型网关</h3><p>${c.office?'公司统一管理，使用本人配额':'本人连接 · 仅更换本机助理的凭据'}</p>
 <label>API Base URL<input id="accessUrl" value="${esc(c.url)}" ${c.office?'readonly':''} autocomplete="off"></label>
 <small>${c.office?'已绑定登录服务。':'限当前公司主机，换主机需管理员更新策略。'} ${c.ca?'已加载专用证书。':'使用系统受信证书。'}</small>
 ${c.office?'':`<label>新的个人 API Key<input id="accessKey" type="password" autocomplete="new-password" placeholder="不显示现有 Key，变更时请重新填写"></label>
 <details><summary>配置内网根证书</summary><small>仅助理使用，不改系统信任。请从管理员处独立核对 SHA-256。</small>
 <input id="accessCA" type="file" accept=".crt,.pem"><input id="accessPin" placeholder="证书 SHA-256"></details>
 <label>默认模型<select id="accessModel">${c.models.map(m=>`<option ${m===c.default?'selected':''}>${esc(m)}</option>`).join('')}</select></label>`}
 <p>在家无法连接内网时，请先连接公司 Tailscale，确认设备已获准访问。</p>
 <div role="alert" id="folderError"></div><div class="tools">${c.office?'':b('测试新连接','accessTest','main')}${b('查额度与模型权限','checkDirectory')}</div>
 <div id="tested"></div>`)
}
async function testConnection(save){
 const p=popup,c=p.c, file=$('#accessCA').files[0]
 try{
  if(file&&file.size>16384)throw Error('请提供小于 16 KiB 的 PEM 公司证书。')
  const fields={op:save?'save':'test',url:$('#accessUrl').value,key:$('#accessKey').value,default:$('#accessModel').value,
   pin:$('#accessPin').value,pem:file?await file.text():'',version:c.version,proof:p.proof||'',confirm:'本人确认'}
  if(p!==popup)return
  $('#folderError').textContent='正在核对公司连接…'
  const result=await api('connections',fields)
  if(p!==popup)return
  $('#folderError').textContent=''
  if(save){hide();await refresh(true);toast('已更新。请重新确认需要的知识提炼和检索授权。');return}
  p.proof=result.proof
  $('#tested').innerHTML=`<p>可用型号　${esc(result.models.join('、'))}</p><p>保存后新任务生效。替换本人助理专用 Key 会清除上一次专用凭据，不修改其他应用的登录。原有检索文本、问答提炼和链接摘要授权将关闭，需重新确认。</p>${b('确认更新个人连接','accessSave','main')}`
 }catch(err){if(p===popup)$('#folderError').textContent=err.message}
}
async function lookupSources(draft='',previous){
 const d=previous?.d||await api('places',{op:'info'})
 popup={op:'lookupSources',d}
 sheet('帮我找业务资料',`<p>用一句话描述任务。勾选本次允许查找的位置，助手将在本机匹配文件名和支持的文本内容。只在你核对选段并确认派活后才发给模型。</p>
 <form id="sourceSearch"><textarea name="text" required maxlength="1800" placeholder="例如，帮我核查 Q7 的 leads，找出统计口径和最近一次月报">${esc(draft)}</textarea>
 ${d.sources.map((s,i)=>`<label class="sourceChoice"><input type="checkbox" name="folder" value="${i}" ${previous?.keys.includes(s.key)?'checked':''}>${esc(s.label)} · ${s.tree?'包含子目录':'仅本层'}</label>`).join('')}
 <div class="tools">${d.sources.length?'<button class="main">在所选位置查找</button>':''}${b('管理资料区','places:sources')}</div></form>
 <div role="status" id="hits"></div>`)
 if(previous)paintHits(previous)
}
function paintHits(result){
 const {d,items,limited,unavailable}=result
 popup.result=result
 $('#hits').innerHTML=`${result.request?b('不使用候选，按原要求派活','withoutSource'):''}<p>${items.length?'找到 '+items.length+' 份可能相关的资料。':'本次没有找到匹配项，可换关键词或选择其他位置。'}${limited?' 只检查了部分文件，请缩小范围。':''}${unavailable?' 有 '+unavailable+' 处未能访问。':''}</p>
 ${items.map((r,i)=>`<div class="diagnosis"><div><b>${esc(r.name)}</b><p>${esc(r.label)}</p><small>${esc(r.reason)}</small></div>${b('看建议片段','candidateFile:'+i)}</div>`).join('')}`
}
async function findSources(form){
 const previous=popup,{d}=popup,text=form.get('text'),keys=form.getAll('folder').map(x=>d.sources[Number(x)].key)
 if(!keys.length){$('#hits').textContent='请勾选本次允许查找的位置。';return}
 $('#hits').textContent='正在本机查找…'
 const found=await api('sourceSearch',{keys:keys.join(','),text,version:d.version})
 if(popup!==previous||document.hidden)return
 paintHits({...found,d,text,keys,request:previous.result?.request})
}
async function viewMatch(j){
 const prior=popup,result=prior.result,r=result.items[j],d=prior.d
 const file=await api('places',{op:'preview',key:r.key,version:d.version,name:r.name})
 if(prior!==popup||document.hidden)return
 if(file.fingerprint!==r.fingerprint)throw Error('文件已经更新，请重新查找。')
 popup={op:'excerpt',result,d,source:r.key,name:r.name,file,draft:result.text}
 sheet(r.name,`<p>已选中建议片段，可调整后再核对。请排除隐私、客户明细和密钥。</p><textarea readonly id="excerpt"></textarea>
 <div class="tools">${b('核对片段并派活','useExcerpt','main')}${b('返回候选','previousResults')}</div>`)
 const box=$('#excerpt'),chars=[...file.text];box.value=file.text;box.focus()
 box.setSelectionRange(chars.slice(0,r.start).join('').length,chars.slice(0,r.start+r.size).join('').length)
}

function modelCard(s){
 const route=s.gatewayFault?'公司网关配置冲突，调用已暂停':s.gatewayDefault?'公司 API 网关 · 默认 '+esc(s.gatewayDefault):'本机 DSH · 打开设置核对通道'
 const summary=Object.entries(modelRoles).map(([key,title])=>{
 const id=s.modelChoices?.[key]
 return `<div class="row"><span>${title}</span><b>${id==='auto'?(s.gatewayDefault?'跟随网关默认':'跟随设备默认'):esc(id||'请核对设置')}</b></div>${s.gatewayDefault?`<small>${esc(s.modelEvidence?.[key]||'本机暂无该配置的调用记录')}</small>`:''}`
 }).join('')
 return `<div class="pane channel"><h3>大模型</h3><div class="private">${route}</div>${summary}${['mining','digest'].map((key,i)=>`<div class="row"><span>${i?'链接摘要':'问答提炼'}</span><b>${!s.permissions[key]?'未授权':s.blocked[key]?'已暂停':'跟随公司默认'}</b></div><small>${esc(s.modelEvidence?.[key]||'暂无调用记录')}</small>`).join('')}<p class="dim">配置与调用分别核对。模型返回后，仍需看任务结果和交付记录。</p><div class="tools">${b('查看与设置大模型','models','main','settings')}${b('网关、API Key 与飞书应用','connections')}${s.gatewayDefault?b('我的额度与模型权限','checkDirectory'):''}</div></div>`
}
function dataCard(){
 const sources=state.datasets||[]
 const registered=state.discovery||[]
 return `<div class="pane channel"><h3>主动查证 · ${registered.length} 个来源</h3>
 <p>仅本人工作台和飞书本人私聊发起的线索核查可用。原群、关联飞书文档和市场映射用于找依据，个人 KM 按参考设置使用。汇总只读，不连接后台账号。</p>
 ${registered.map(d=>`<div class="diagnosis"><b>${esc(d.product)} · ${esc(d.card)}</b>　${Date.now()>=d.expires*1000?'已过期':'有效至 '+esc(new Date(d.expires*1000).toLocaleDateString())}<small>来源版本 ${esc(d.revision.slice(0,12))} · 每次重新核对权限和数据</small><details><summary>数据服务接入版本</summary><code>${esc(d.revision)}</code></details>${b('停止自动查证','removeSource:'+d.key,'link')}</div>`).join('')||'<small>尚未持续授权。在关联任务上点「只读查证」，确认范围后可选择今后自动查。</small>'}
 <details><summary>资料与执行范围</summary><p>仅检查选定日期的本机 Meta 日报和对应市场的专用汇总。群聊原文、广告账号和汇总均不交给模型。工作文件按任务隔离，资料目录不因一句聊天授权而开放。</p></details></div>
 <div class="pane channel"><h3>个人数据源 · ${sources.length}</h3><p class="dim">仅在本人工作台复用你选定的日汇总。不会因此持续读取文件夹、访问客户系统或同步到 KM。</p>${sources.map(d=>`<div class="diagnosis">${esc(d.label)}<div class="tools">${b('停止复用并移除','forget:'+d.id,'link')}</div></div>`).join('')||'<p>在受阻任务中补充日汇总时，可选择留给下次核查。</p>'}</div>`
}
function modelDialog(info){
 popup={op:'models',info}
 const {provider,models,selected,editable,managed,stale}=info
 const channel=editable?esc(provider)+(info.gateway?' · 网关默认 ':' · 设备默认 ')+esc(info.default):managed?'管理员指定了模型通道。请联系管理员核对实际模型。':'暂时无法核实可用模型，请检查本机模型工具和登录状态。'
 const controls=Object.entries(modelRoles).map(([key,title])=>{
 const choice=selected?.[key]||'auto'
 if(!editable)return `<p>${title} · ${choice==='auto'?'跟随设备默认':esc(choice)+'（待核对）'}</p>`
 const options={auto:'跟随默认 · '+info.default,...models}
 return `<label class="model-choice">${title}<select id="model-${key}">${Object.entries(options).map(([id,name])=>`<option value="${esc(id)}" ${id===choice?'selected':''}>${esc(name)}</option>`).join('')}</select></label>`
 }).join('')
 $('#overlay').innerHTML=`<div class="shade"><div class="modal pane" role="dialog" aria-modal="true"><div class="row"><h2>大模型设置</h2>${b('','close','icon','close','关闭')}</div>
 <p class="note">${channel}</p>${stale?'<p>原选择有异常或通道已变化，请重新确认或恢复默认。</p>':''}${controls}
 <p class="dim">${info.gateway?'选项来自本机配置的公司网关，模型费用和可用性由网关决定。':editable?'Flash 适合日常回复，Pro 可用于复杂分析，耗时和费用可能增加。':''}查看配置不会发起试用。实际可用性与额度以当前账号为准。</p>
 <div class="tools">${editable?b('核对更改','applyModels','main'):''}${stale||Object.values(selected||{}).some(x=>x!=='auto')?b('全部恢复默认','applyModels:reset'):''}${b('取消','close','link')}</div></div></div>`
}
function confirmModels(reset){
 const info=popup.info
 const roles=Object.keys(modelRoles)
 const next=roles.map(key=>reset?'auto':$('#model-'+key).value)
 const show=v=>v==='auto'?'跟随默认 · '+esc(info.default):esc(v||'设置异常')
 if(!info.stale&&roles.every((k,i)=>next[i]===info.selected[k]))return toast('选择没有变化')
 const changes=roles.map((k,i)=>`<p>${modelRoles[k]}　${show(info.selected?.[k])} → ${show(next[i])}</p>`).join('')
 popup={op:'permission',key:'models',val:next.join(','),version:info.version}
 $('#overlay').innerHTML=`<div class="shade"><div class="modal pane" role="dialog" aria-modal="true"><h2>确认更改模型？</h2>${changes}<p class="note">下次回复或执行时生效。已开始的工作、其他应用和数据权限保持不变。</p><div class="tools">${b('确认保存','savePermission','main')+b('取消','close')}</div></div></div>`
}
function businessCard(){
 const bySite=new Map(),active=(state.cases?.items||[]).filter(i=>i.diagnostic?.active)
 for(const d of state.cases?.diagnostics||[]){
  const site=d.site||d.label.split(' · ')[0]
  if(!bySite.has(site)||d.gateway)bySite.set(site,d)
 }
 const rows=[...bySite].map(([site,d])=>`<div class="diagnosis"><b>${esc(site)}</b><p>${esc(d.tools)}</p>
 <small>${d.gateway?'业务网关可选 · '+esc(Object.values(d.gateway.names).join('、')):'当前没有匹配的网关工具'}</small></div>`).join('')
 return '<div class="pane"><h3>业务系统与数据权限</h3><p>在「飞书协助 → 自主跟进」按事项选择站点、日期及允许使用的来源。登记不会自动查数。</p>'+
 (rows||'<p class="dim">暂无可用来源。请检查接收和执行开关，或联系管理员登记本人可读的业务范围。</p>')+
 ([...bySite.values()].some(x=>x.gateway)?b('核对我的网关工具','businessCheck','main')+'<p class="dim">仅核对工具目录和定义，不查询报表。账户是否有数据，以实际核查为准。</p>':'')+
 '<h4>已授权事项 · '+active.length+'</h4>'+(active.length?'<p>打开对应事项可重新核查或撤销后台读取。</p>':'')+
 active.map(i=>b(i.title,'case:show:'+i.id,'link')).join('')+'</div>'
}
async function businessCheck(){
 const ticket=popup={op:'businessCheck'}
 sheet('核对业务网关','<p>正在检查本机登记与本人可见的工具目录…</p>')
 try{
  const r=await api('businessTools')
  if(popup!==ticket||document.hidden)return
  sheet('我的网关工具',Object.entries(r.sites).map(([site,items])=>'<h3>'+esc(site)+'</h3>'+
   items.map(t=>'<p>'+esc(t.label)+' · '+(t.ready?'目录匹配':'未提供或定义已变，请联系管理员')+'</p>').join('')).join('')+
   '<p class="dim">本次未读业务数据。查询权限、字段和覆盖范围在实际核查时验证。</p>')
 }catch(e){if(popup===ticket&&!document.hidden)sheet('暂时无法核对','<p>'+esc(e.message)+'</p>')}
}
function connections(){
 const s=state.settings,p=s.permissions
 const status=(name,ok,note)=>'<div class="diagnosis"><div class="row"><b>'+name+'</b><span class="flex"></span><span class="'+(ok?'good':'warn')+'">'+(ok?'已连接':'待检查')+'</span></div><small>'+esc(note)+'</small></div>'
 const tile=(key)=>{
  const [title,body]=permissions[key],on=p[key],reason=s.blocked[key],basis=s.origins[key]
  const confirm=on&&basis==='沿用原设置'?b('确认沿用','change:'+key+':on','confirm'):''
  return `<div class="access"><div><b>${title}</b><p>${body}</p><small>${basis} · <span class="${on&&reason?'caution':''}">${!on?'已停用':reason||'已允许'}</span></small>${confirm}</div>
  <button type="button" role="switch" aria-label="${title}" aria-checked="${on}" data-do="change:${key}:${on?'off':'on'}"><i></i>${on?'允许':'关闭'}</button></div>`
 }
 const card=s.templates[s.role]
 const kmNote={off:'未连接，请联系管理员分配本人设备。',paused:'同步已暂停，暂不使用远端知识。',error:'同步失败，请检查公司网络与设备准入。',pending:'等待首次同步。',stale:'超过 15 分钟未核实，请检查同步服务和网络。',ok:'最近同步成功。'}
 const syncInfo=s.syncMode==='existing'?(s.uploadPaused?'上传已暂停。':'双向同步，可上传本机教材和处理采集任务。'):s.syncMode==='personal'?'仅下载，逐条提交个人经验需另行授权。':''
 const controls=s.syncMode==='off'?'':`<p class="dim">本机待处理 · 同步 ${s.pendingReports}　采集 ${s.pendingMining??'数量未知，请核对本机队列'}　经验 ${s.pendingDesk}</p>
 <div class="tools">${s.syncMode==='existing'&&!s.syncPaused?b(s.uploadPaused?'恢复上传':'仅暂停上传','change:upload:'+(s.uploadPaused?'on':'off')):''}
 ${b(s.syncPaused?'恢复同步':'暂停全部同步','change:sync:'+(s.syncPaused?'on':'off'),'link')}</div>`
 const results=health?`<div class="checkline">${esc(health.checked)} 核对通过 · 飞书本人及必要授权<br>${health.current?'当前版本与安装记录一致':'请核对当前版本'} · ${health.credential?'找到本机模型凭据来源':'未确认凭据来源，请核对受管通道'}<br>${health.backup?'最近备份清单 '+esc(health.backup)+'，恢复前须校验':'未检测到本机备份清单'}</div>`:''
 return heading(s.first?'欢迎使用个人助理':'设置与连接',s.first?'先检查连接，再决定让助理做什么。可以只记待办，稍后开启其他能力。':'你可以管理消息、执行、知识与外发。每项变更需本人确认。',b('运行连接自检','check','main','reset'))+
 '<div class="settings"><section>'+businessCard()+folderCard()+modelCard(s)+dataCard()+'<div class="pane"><h3>账号与服务</h3>'+results+
 status('飞书 · '+esc(s.account)+' · 本人私聊',true,(p.receive?'接收已允许':'接收已关闭')+'。群清单中可读 '+s.readable+' / '+s.groupCount+'。'+(s.bots?'允许处理机器人消息。':'不回复其他机器人。')+'按原授权处理，发送另行判断。')+
 status(s.gatewayDefault?'AI 回复 · 公司网关':s.managedModel?'AI 回复 · 指定通道':'AI 回复 · 本机配置',s.reply,s.reply?'回复进程在线。'+(p.send?'已允许发信。':'自动发信已关闭。'):'检查模型登录及回复服务。')+
 status('任务执行服务',s.worker,s.worker?'执行进程在线。使用'+(s.customRoot?'指定':'默认')+'工作目录，任务相互隔离。':'请在安装包中修复执行服务。')+
 '<p class="dim">自检核对身份、必要授权和本机安装。进程状态来自心跳，未调用模型或测试发信。点击「我的额度与模型权限」核对网关。调整预算请联系管理员。</p></div>'+
 '<div class="pane"><h3>个人 KM</h3>'+status('同步范围',s.km==='ok',kmNote[s.km]+(state.sync?' 上次成功 '+state.sync+'。':'')+syncInfo)+controls+
 (s.canConnect?b('连接管理员已分配的 KM','change:connect:on','main'):'')+'</div>'+
 '<div class="pane"><h3>常用草稿模板</h3><div class="choices">'+Object.entries(s.templates).map(([id,x])=>b(x[0],'change:role:'+id,s.role===id?'main':'ghost')).join('')+
 '</div><p class="dim">只调整草稿，不改变模型、权限和长期规则。</p>'+b('试写一份 · '+card[1],'template','ghost')+'</div></section>'+
 '<section><div class="pane"><h3>数据与隐私</h3><p>收件箱、任务、备注和执行记录保存在本机。模型会收到相应任务的必要材料。个人 KM 在服务器保存，本机缓存。</p><p class="dim">共享标记、允许引用和实际团队可见范围分别核实。已交付文件、模型请求和备份不会随撤权删除。</p><h3>工作与数据权限</h3>'+Object.keys(permissions).map(tile).join('')+
 '<p class="dim">已启动的请求和已发送的内容无法撤回。提交经验、确认采用与团队共享分别决定。</p>'+
 (s.first?b('完成设置，进入收件箱','finish','main'):'')+'</div>'+
 '<div class="pane"><h3>版本与维护</h3><p>本机版本 <code>'+esc(s.release||'未登记')+'</code></p><details><summary>重新连接、升级与回退</summary><p class="dim">Mac 在可信包内选「连接与修复」，用原账号登录。升级前先备份，双击「安装或升级」后重开工作台。Windows 运行 check.cmd 检查服务，再打开 workspace.cmd。回退前请管理员核验备份，保留新工作记录和权限选择。更换使用者需要独立系统账号。</p></details></div></section></div>'
}
function change(key,val){
 const role=key==='role',s=state.settings
 const connect=key==='connect'
 const sync=syncActions[key],keep=val==='on'&&s.permissions[key]
 const label=sync?(val==='on'?'恢复':'暂停')+sync[0]:keep?'确认沿用「'+permissions[key][0]+'」':connect?'连接个人 KM':role?'使用「'+s.templates[val][0]+'」模板':(val==='on'?'开启':'关闭')+'「'+permissions[key][0]+'」'
 const note=sync?sync[1]+(s.pendingMining===null?' 本机采集队列无法读取，待处理总数未知。':' 待核对的同步、采集及经验共 '+(s.pendingReports+s.pendingMining+s.pendingDesk)+' 条。')+'已发出的请求无法撤回。':key==='send'&&!keep&&val==='on'?'以本人身份发送回复、提醒和交付摘要。原发件箱待发 '+s.unsent+' 条，恢复时将转交人工核对，不自动补发。尚未处理的来信和到期提醒仍可能触发新回复。':connect?'会向管理员指定的服务核对身份和设备。连接后仅下载本人可见的知识，不上传本地记录、不领取远程采集任务。提交个人经验需要另行授权。':role?'仅更新本人的草稿模板，不会提交任务。':permissions[key][1]+' '+permissions[key][2]
 popup={op:'permission',key,val,version:s.version}
 $('#overlay').innerHTML='<div class="shade"><div class="modal pane" role="dialog" aria-modal="true"><h2>'+esc(label)+'？</h2><p>'+esc(note)+'</p><div class="tools">'+b('取消','close')+b('本人确认','savePermission','main')+'</div></div></div>'
 $('#overlay button').focus()
}
async function savePermission(choice){
 const {key,val,version}=choice
 hide()
 health=null
 await api('settings',{key,value:val,version,confirm:'本人确认'})
 if(key==='finish')view='inbox'
 await refresh(true);toast('设置已保存')
}

async function refresh(force=false){
 if(locked){
  if(!force)return
  const result=await api('check')
  if(result.stage)return recovery(result.stage)
  locked=false
 }
 const tick=++stamp
 try{
 const data=await api('snapshot')
 if(tick===stamp&&state&&state.entries.some(t=>t.binding&&!data.entries.some(n=>n.key===t.key&&n.binding===t.binding))){
 clearSources();paintSources()
 }
 if(tick!==stamp)return
 if(!force&&(popup||busy||document.activeElement.matches('input,textarea')||$('#talk input')?.value||$('#caseQuery input')?.value)){
  verifySources()
  return
 }
 if(force||alertText||JSON.stringify(data)!==JSON.stringify(state)){
 if(!state&&data.settings?.first)view='settings'
 state=data;alertText=''
 if(!current())selected=state.entries[0]?.key
 if(view==='km'){
 const next=await api('knowledge',{text:search,page:String(page),category:tier})
 if(tick!==stamp)return
 lib=next;page=lib.page
 }
 render()
 }
 verifySources()
 }catch(err){
 if(tick!==stamp)return
 recovery('offline')
 try{const result=await api('diagnostics');if(tick===stamp)recovery(result.stage)}catch{}
 }
}
const heading=(title,description,buttons='')=>`<div class="heading row"><div><h1>${esc(title)}</h1><p class="dim">${esc(description)}</p></div><div class="tools">${buttons}</div></div>`
function list(){
 return groups.map((g,n)=>{
 const rows=group(n)
 if(!rows.length)return ''
 const items=rows.map(t=>`<button class="entry ${selected===t.key?'selected':''}" data-do="open:${t.key}">${ico(t)}<div class="grow"><b>${esc(titleOf(t))}</b><small>${t.handled?'原状态 · ':''}${esc(t.label)}${t.watch?' · 已约复查':''}</small><small>${esc(sourceOf(t))}</small></div><time>${esc(t.time.slice(5,10))}</time></button>`).join('')
 if(n===4)return `<details class="archive" ${search||current()?.handled?'open':''}><summary>${g} · ${rows.length}　查看或恢复跟进</summary>${items}</details>`
 return `<div class="group"><i></i>${g}<span>${rows.length}</span></div>`+items
 }).join('')||'<div class="empty">暂无匹配记录</div>'
}
function taskActions(t){
 if((t.handled&&!['finish','check'].includes(t.decision))||(!t.context&&(!origin(t)||(origin(t).edited&&!['finish','check'].includes(t.decision)))))return ''
 const buttons={approve:b('批准派发','ask:routeApprove','main')+b('不批准','ask:routeReject'),
  take:b('我来接手','ask:routeTake','main'),finish:b('我已线下办完，记录依据','ask:routeFinish','main'),
  check:b('已自行核对交付，记录依据','ask:recordDelivery','main'),
  accept:b('我已核对结果','ask:routeAccept','main')}
 return buttons[t.decision]?'<div class="tools">'+buttons[t.decision]+'</div>':''
}
function routeLog(){
 const r=state.routing
 if(!r||!r.recent.length&&!r.attention)return ''
 return `<details class="pane route-log"><summary>消息处理记录 · ${r.attention?'有 '+r.attention+' 件异常待核对':'最近的群消息如何处理'}</summary>
 <p class="dim">仅展示处理依据，不显示消息正文。回复核验和实际办结分别记录。</p>
 ${r.alerts.map(a=>`<p class="limited">${esc(a.time)}　${esc(a.reason)}</p>`).join('')}
 ${r.recent.map(a=>`<div class="row"><small>${esc(a.time)}</small><span class="flex">${esc(a.reason)}</span><small>${esc(a.delivery)}</small>${a.key&&array().some(t=>t.key===a.key)?b('看任务','open:'+a.key,'link'):''}</div>`).join('')}</details>`
}
function contextFor(t){
 const r=origin(t)
 if(t.context)return t.linked?b('回到关联任务','open:'+t.linked,'link','left'):''
 if(!r)return `<div class="limited">${t.binding?(checkedAt?'原消息暂未通过核验，已隐藏来源。':'正在用本人身份核对原消息…'):'当前无法核验来源。可给任务起简称或写私人备注。'} ${t.binding?b('重新核对','verify','link'):''}</div>`
 return `<div class="origin"><div class="tools"><a href="${esc(r.link)}" target="_blank" rel="noopener noreferrer">回飞书看原消息 ↗</a><small>${esc(r.time)} · 本人可读${r.edited?' · 原文有编辑，请核对变更':''}</small></div>
 ${r.deliveryNote&&r.deliveryNote.revision===t.revision?`<p class="note">本人核对依据 · ${esc(r.deliveryNote.text)}</p>`:''}
 ${r.result?`<p class="note">${esc(r.result)}</p>${(r.files||[]).map((name,i)=>b('查看 '+name,'preview:'+i,'link')).join('')}`:''}
 ${taskActions(t)}${r.brief?`<details><summary>查看任务书 · 以审批与后续修订为准</summary><p>${esc(r.brief)}</p></details>`:''}</div>`
}
function inputGuide(t){
 const q=t.input
 if(!q)return ''
 const lead=q.kind==='leads'
 const matches=lead?state.datasets.filter(d=>['product','site','metric'].every(k=>!q[k]||q[k]===d[k])).length:0
 const missing=lead?['product','site','metric','start'].map((k,i)=>q[k]?'':['产品','站点','线索口径','日期'][i]).filter(Boolean):[]
 const title=lead?(missing.length?'需要确认'+missing.join('、'):'需要核对线索来源'):q.kind==='limit'?'已达尝试上限':'补充后可继续'
 const next=lead&&array().find(a=>a.parent===t.key&&a.input?.kind==='leads'&&a.input.product===q.product)
 if(t.discovery&&state.settings.permissions.execute){
  const r=t.discovery
  return `<div class="resume"><h3>先查 ${esc(q.product)} 的线索来源</h3>
  <p>核对关联任务 ${esc(r.card)} 的原消息、原群近 21 天的相关讨论、关联文档和本机日报。按设置参考个人知识。不会消耗重试次数，原文不交给模型。</p>
  <div class="tools">${b('只读查证','discover','main','search')}${!q.tracking&&!q.metric?b('改查其他口径','supply'):''}${r.active?b('管理自动查证','view:settings','link'):''}
  ${next?b('查看后续任务，请只选一张卡继续','open:'+next.key,'link'):''}</div></div>`
 }
 return `<div class="resume"><h3>${title}</h3><p>${esc(q.hint)}</p>
 ${lead?`<p>表单提交、广告归因和筛选后的有效线索，统计结果可能不同。本人可选日汇总 ${matches} 份，日期还需核实。${!q.metric||q.metric==='广告归因'?'也可指定日期检查本机 Meta 缓存。':''}</p>`:''}
 <div class="tools">${q.kind==='settings'||!state.settings.permissions.execute?b('检查设置','view:settings'):''}${q.kind!=='limit'&&state.settings.permissions.execute?b(lead?'选数据并继续':'补资料并继续','supply','main','plus'):''}${next?b('查看后续任务，请只选一张卡继续','open:'+next.key,'link'):''}</div></div>`
}
function inputPane(title,content){
 return `<div class="shade"><div class="modal pane inputs" role="dialog" aria-modal="true"><div class="row"><h2>${title}</h2>${b('','close','icon','close','关闭')}</div>${content}</div></div>`
}
async function investigate(item,fields={}){
 const q=item.input,r=item.discovery
 popup={op:'discover',item}
 $('#overlay').innerHTML=inputPane('正在核对 '+esc(q.product)+' 的来源','<p role="status">正在核实原群、关联资料和汇总覆盖情况…</p>')
 const binding={key:item.key,version:item.version,...fields}
 let a
 try{a=await api('discover',{...binding,request:crypto.randomUUID()})}
 catch(err){hide();throw err}
 popup.fields={...binding,ready:a.ready?'yes':'no',revision:a.revision,export:a.export,proof:a.proof,until:a.until}
 const sites=a.sites.filter(s=>!q.site||q.site===s)
 const pick=sites.length&&!q.ambiguous&&q.start===q.end&&!a.ready?`<form id="investigate"><div class="pair">
 <label>广告归因市场<select name="site" required>${sites.length>1?'<option value="">请选择</option>':''}${sites.map(s=>`<option ${s===fields.site?'selected':''}>${esc(s)}</option>`).join('')}</select></label>
 <label>核查日期<input name="day" type="date" required value="${esc(q.start||fields.day||'')}" ${q.start?'readonly':''}></label></div>
 <button type="submit" class="main">核对当日 SignUp</button></form>`:''
 $('#overlay').innerHTML=inputPane(a.ready?'归因日汇总已核实':'查证结果 · 仍有待核实项',`<div class="note">${esc(a.summary)}</div>${pick}
 <div class="tools">${a.ready?b('确认并继续原任务','resumeDiscovery','main'):''}
 ${!r.active&&a.revision?b('设置同产品自动查证','askSource'):''}${b('关闭','close','link')}</div>
 <small>仅本次查证。五分钟内可确认，关闭后不保留预览。</small>`)
}
function inputDialog(item,words='',suggested={}){
 const q=item.input
 if(!q||q.kind==='limit')return toast(q?.hint||'请先刷新任务')
 if(!state.settings.permissions.execute)return toast('请先在设置与连接中开启执行任务')
 const lead=q.kind==='leads',sources=state.datasets.filter(d=>['product','site','metric'].every(k=>!q[k]||q[k]===d[k]))
 const stateOfInput=popup={op:'resume',item,request:crypto.randomUUID()}
 const field=(key,label,type='text')=>`<label>${label}<input type="${type}" name="${key}" required value="${esc(q[key])}" ${q[key]?'readonly':''}></label>`
 const controls=lead?`<p>仅在本机核对每日合计。原表不交给模型，不发送飞书消息。请勿提供姓名、电话或客户明细。</p>
 <label>选择来源<select name="source"><option value="">粘贴或选择日汇总表</option>${sources.map(d=>`<option value="${d.id}">已授权 · ${esc(d.label)}</option>`).join('')}${!item.discovery&&(!q.metric||q.metric==='广告归因')?'<option value="meta">本机 Meta 广告缓存 · 按日期只读</option>':''}</select></label>
 <div id="sheet"><label>选择 UTF-8 文件 · 最多 24 KB<input type="file" accept=".csv,.tsv,.txt"></label>
 <label>或粘贴表格 · 支持逗号和制表符<textarea name="data" placeholder="日期,产品,站点,口径,线索数&#10;2026-01-01,P1,US,站点留资,8"></textarea></label>
 <label><input name="keep" type="checkbox" value="yes">允许下次核查复用整份日汇总</label><small>只保存校验后的每日数字和口径。随时可在设置与连接中移除。</small></div>
 <p id="metaHint" hidden>只在你点核对时读取本机已缓存的广告系列日报，最多 31 天。按名称中的产品代码检查 lead 转化，不连接广告账号。</p>
 <div class="pair">${field('product','产品代码')}${field('site','站点代码，如 US')}</div>
 <label>线索口径<select name="metric" required><option value="">请选择</option>${['站点留资','广告归因','有效线索'].filter(m=>(!item.discovery||m!=='广告归因')&&(!q.metric||m===q.metric)).map(m=>`<option ${m===q.metric?'selected':''}>${m}</option>`).join('')}</select></label>
 <small>站点留资看表单提交，广告归因看平台记录，有效线索看业务筛选后的结果。</small>
 <div class="pair">${field('start','开始日期','date')}${field('end','结束日期','date')}</div>
 ${q.ambiguous?'<label><input type="checkbox" required name="subtotal" value="yes">本轮只核对所选区间合计，其他分析另行处理</label>':''}`:
 `<p>补充内容会随原任务交给已配置的模型处理。请先脱敏，不要填写密码、客户信息或目录授权。</p><label>本次补充<textarea required name="data" maxlength="1800">${esc(words)}</textarea></label>`
 $('#overlay').innerHTML=inputPane(lead?'核对线索数据':'补充到原任务',`<form id="inputForm">${controls}<div role="alert"></div><div class="tools"><button type="submit" class="main">核对资料</button>${b('取消','close','link')}</div></form>`)
 if(!lead)return
 const f=$('#inputForm').elements,upload=$('#sheet input[type=file]')
 for(const k of ['product','site','metric','start','end'])if(suggested[k]&&!q[k])f[k].value=suggested[k]
 function suggest(){
  const rows=f.data.value.trim().split(/\r?\n/).slice(1).map(r=>r.split(/[,\t]/))
  if(!rows.length||rows.some(r=>r.length!==5))return
  const dates=rows.map(r=>r[0].trim()).sort()
  const [,product,site,metric]=rows[0]
  for(const [k,v] of Object.entries({product,site,metric,start:dates[0],end:dates.at(-1)}))if(!q[k]&&!f[k].value)f[k].value=v.trim()
 }
 f.data.oninput=suggest
 f.source.onchange=()=>{
  const id=f.source.value,d=sources.find(d=>d.id===id)
  $('#sheet').hidden=!!id;$('#metaHint').hidden=id!=='meta'
  f.data.value='';upload.value='';f.keep.checked=false
  for(const k of ['product','site','metric','start','end'])f[k].value=q[k]||suggested[k]||d?.[k]||(k==='metric'&&id==='meta'?'广告归因':'')
  $('#inputForm [role=alert]').textContent=''
 }
 upload.onchange=async()=>{
  const file=upload.files[0]
  if(!file)return
  const alert=$('#inputForm [role=alert]')
  f.data.value='';alert.textContent=''
  if(file.size>24000){alert.textContent='日汇总超过 24 KB，请拆分后选择';return}
  try{
   const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer())
   if(popup!==stateOfInput||upload.files[0]!==file)return
   f.data.value=text;suggest()
  }catch{alert.textContent='请检查文件内容和 UTF-8 编码'}
 }
}
async function previewInput(form){
 const {item,request}=popup
 const fields={key:item.key,version:item.version,request,...Object.fromEntries(form)}
 for(const k of ['product','site'])if(fields[k])fields[k]=fields[k].trim().toUpperCase()
 let result
 try{result=await api('previewInput',fields)}
 catch(err){const alert=$('#inputForm [role=alert]');alert.textContent=err.message;alert.scrollIntoView({block:'nearest'});return}
 popup.fields={...fields,proof:result.proof};popup.form=$('#overlay').firstElementChild
 $('#overlay').innerHTML=inputPane('确认继续原任务？',`<p>${esc(titleOf(item))} · 第 ${item.attempt+1} 轮</p><div class="note">${esc(result.preview)}</div>
 <p>${item.input.kind==='leads'?'本机核对，保留核查结果。':'确认后交给当前执行模型。'}${result.keep?'允许本人后续复用整份汇总 · '+esc(result.keep):'本次不新增可复用数据源。'}</p>
 <div class="tools">${b('确认继续原任务','confirmInput','main')}${b('返回修改','editInput')}${b('取消','close','link')}</div>`)
}
function detail(t){
 if(!t)return '<div class="empty">选择一件工作查看详情</div>'
 let buttons='',quick='',shortcuts=''
 const tool=(label,action,help)=>`<button type="button" data-do="${action}"><b>${label}</b><small>${help}</small></button>`
 if(t.key[0]==='T'){
 if(t.context)buttons+=taskActions(t)
 if(t.handled)quick=b('恢复跟进','ask:reopen','main','reset')+'<small>移回收件箱。之前的私人提醒不会重启。</small>'
 else if(t.group<2&&t.decision!=='approve')quick=b('收起本轮提醒','ask:handled',t.canReview?'ghost':'main','check')+'<small>只收起这轮提醒。任务仍保留原状态，未对外发言。</small>'
 if(t.watch)buttons+=b((t.watch.due?'复查已到期 · ':'查看提醒 · ')+t.watch.time,'open:'+t.watch.key,'ghost','time')
 else if(t.canWatch)buttons+=b('定时提醒我复查','ask:watch','ghost','time')
 if(t.context&&!t.handled&&(!t.decision||t.input)&&t.label!=='本人已办结'){
 if(t.canReview)buttons+=b('验收通过','ask:验收','main','check')+b('退回修改','ask:退回')
 if(t.returned)buttons+=b('办结退回','ask:办结退回')
 if(t.group!==3&&(!t.input||t.input.kind==='limit'))buttons+=b('补充要求再做一版','ask:revise','ghost','plus')
 if(t.group===2||t.canReview||t.returned)buttons+=b('提炼为经验草稿','ask:沉淀','link','book')
 }
 shortcuts=tool(t.alias?'修改任务简称':'给任务起简称','ask:alias','仅自己可见，方便识别和搜索')+
 tool(t.note?'修改私人备注':'写私人备注','ask:note','记进度或约定，只保存在本机')
 if(!t.context&&origin(t)&&t.group<3)shortcuts+=tool('起草回复','draftReply','按当前状态生成草稿，不发送')+tool('新建分析任务','ask:assist','独立分析，不接手原任务，不附群聊原文')
 }else if(t.context&&t.group!==2){
 quick=b('已处理','ask:完成跟进','main','check')+'<small>办结这条跟进并停止提醒，记录移至已完成。</small>'
 buttons=b('更新跟进进展','ask:更新跟进')+b('调整提醒时间','ask:postpone')
 }
 return `<section class="detail">${b('所有任务','back','back','left')}<div><div class="meta">${badge(t)}<span class="flex">${ic('time',14)}${esc(t.time)}</span><span>${esc(sourceOf(t))}</span>${t.attempt?`<span>第 ${t.attempt} 轮</span>`:''}${t.parent?b(t.related?'回到群任务':'查看上版','open:'+t.parent,'link'):''}</div><h2>${esc(titleOf(t))}</h2>${t.alias&&(t.context||origin(t))?`<small>原主题 · ${esc(origin(t)?.title||t.title)}</small>`:''}${contextFor(t)}</div>${inputGuide(t)}
 <div class="note"><h3>${ic('spark',18)}${esc(t.handled?'已收起提醒 · '+t.handledAt:t.label)}</h3>${t.handled||t.input?.kind==='leads'&&!t.discovery?`<details><summary>原任务状态 · ${esc(t.label)}</summary><p>${esc(t.summary)}</p></details>`:`<p>${esc(t.summary)}</p>`}${t.stage?`<p class="dim">${esc(t.stage)}</p>`:''}${t.files.map((f,i)=>`<div class="tools">${b('查看 '+f.name,'preview:'+i,'ghost','sheet')+b('下载','download:'+i,'link')}<small>${esc(f.bytes)} B</small></div>`).join('')}<div class="tools">${buttons}</div>${quick?`<div class="quick">${quick}</div>`:''}</div>
 ${shortcuts?`<div class="shortcuts">${shortcuts}</div>`:''}
 ${t.children?.length?`<div class="tools">关联的本人任务 ${t.children.map(c=>b((array().find(x=>x.key===c.key)?.title||'任务')+' · '+c.label,'open:'+c.key,'link')).join('')}</div>`:''}
 ${t.refs?.length?`<div class="small">提供给执行端的参考　${esc(t.refs.join('、'))}</div>${methodFeedback(t)}`:''}
 ${t.handled?'':evidence(t)}
 ${t.note?`<div class="private">私人备注　${esc(t.note)}</div>`:''}
 ${!t.handled&&!t.context?`<div class="composer"><form id="talk" class="compose"><input required maxlength="450" name="text" placeholder="例如，明天下午三点提醒我核对附件" aria-label="接着说"><button class="main" aria-label="提交">${ic('go')}</button></form><div class="small">查进度、定提醒、记备注或起草回复。说「帮我整理复验清单」可新建本人任务。审批和发送请回原会话。</div></div>`:''}
 <div class="journal"><h3>处理记录</h3>${t.logs.map(([when,text])=>`<div class="ev"><i></i><time>${esc(when.slice(5))}</time><span>${esc(text)}</span></div>`).join('')}</div>
 ${!t.handled&&t.context?`<div class="composer"><form id="talk" class="compose"><input required maxlength="450" name="text" placeholder="${t.input?.kind==='leads'?'例如，核查 US 站点留资 2026-01-01 至 2026-01-07':t.key[0]==='T'?'补充要求，或问「这件事进展如何？」':'例如，这件事已经办完了'}" aria-label="接着说"><button class="main" aria-label="提交">${ic('go')}</button></form><div class="small">${t.private?'仅本人工作台可见，不会通知群聊或改动原任务。':'只处理这件事。自由问答请在飞书本人私聊继续。'}</div></div>`:''}</section>`
}
function inbox(){
 const n=groups.map((_,j)=>state.entries.filter(t=>t.group===j).length)
 const buttons=b('跟进飞书','case:new','ghost','tray')+b('记跟进','ask:follow','ghost','time')+b('交代新任务','ask:new','main','plus')
 const unresolved=state.entries.filter(t=>t.handled&&['finish','check'].includes(t.decision))
 const attention=(state.cases?.items||[]).filter(i=>i.attention).length
 const reminders=unresolved.length?`<details class="pane"><summary>已收起提醒，还有 ${unresolved.length} 件可补记结果或核对交付</summary>
 <p class="dim">只收起提醒不会办结任务。点开一项，核对后再决定，不会自动重发。</p>
 ${unresolved.map(t=>`<div class="row">${b(titleOf(t),'open:'+t.key,'link')}<span class="flex"></span>${esc(t.label)}</div>`).join('')}</details>`:''
 const top=heading(n[0]?`有 ${n[0]} 件事等你处理`:attention?'有 '+attention+' 件飞书协助待核对':unresolved.length?'没有新待办，已收起事项可补记结果':'目前没有需要你处理的事',`${n[1]} 件跟进中　·　${n[2]} 件已完成　·　${n[3]} 件已取消${n[4]?'　·　'+n[4]+' 件已收起提醒':''}`,buttons)+casePanel()+reminders+routeLog()
 if(!state.entries.length)return top+'<div class="pane empty">从「交代新任务」开始，或在飞书本人私聊中交代一件事。</div>'
 if(view==='board'&&!opened)return top+`<div class="board">${groups.map((g,n)=>n===4&&!group(n).length?'':`<section class="lane"><div class="row"><b>${g}</b><span class="badge s${n}">${group(n).length}</span></div>${group(n).map(t=>`<button data-do="open:${t.key}" class="ticket pane"><div class="flex">${ico(t)}<strong>${esc(titleOf(t))}</strong></div><small>${esc(sourceOf(t))}</small><p>${esc(t.handled?'已收起，可恢复跟进':t.summary.slice(0,62))}</p><div class="row">${badge(t)}<small>${esc(t.time)}</small></div></button>`).join('')||'<div class="empty">暂无事项</div>'}</section>`).join('')}</div>`
 if(view==='board')return top+`<div class="pane">${b('返回看板','back','link','left')+detail(current())}</div>`
 return top+`<div class="inbox pane ${opened?'opened':''}"><aside><label class="search">${ic('search')}<input id="filter" value="${esc(search)}" placeholder="搜索任务、#卡号、简称或备注"></label><div id="list">${list()}</div></aside>${detail(current())}</div>`
}
function methods(){
 const km={queued:'等待提交',submitted:'KM 已接收，请到控制台核对',retry:'等待重试',rejected:'未被接收',cancelled:'已取消'}
 return `<div class="methods">${heading('知识与成长','工作经验先留在本机，确认后才可参考。投稿 KM 由你选择。',b('记录做法','ask:method','main','plus'))}
 ${growthPanel()}
 <div class="row"><h2>工作经验</h2>${methodFilter==='all'?'':b('显示全部','learn:all','link')}</div>
 ${state.suggestions.map(x=>`<div class="note">${esc(x)}</div>`).join('')}
 ${filteredMethods().map(t=>{
 const a=(label,op,cls='ghost')=>b(label,'ask:'+op+':'+t.key,cls)
 const active=t.state==='active'
 const tag=active&&t.revisit?'已暂停参考 · 待复核':t.reason||({active:'已生效',draft:'待确认',retired:'已停用'})[t.state]
 let actions=t.reason?a('编辑成草稿','save','main')+a('忽略','ignore'):t.state==='draft'?a('确认使用','确认经验','main'):''
 if(t.state==='draft')actions+=a('编辑','纠正经验')+(state.kmEnabled&&state.settings.permissions.submit?a('确认使用并提交 KM','confirmKM'):'')
 if(active)actions+=(t.revisit?a('复核后恢复参考','useful'):b('照这个方法派活','reuse:'+t.key,'main')+a('有用','useful')+a('不适用','negative'))+a('纠正做法','纠正经验')+((t.km&&t.km!=='cancelled')||!state.kmEnabled||t.revisit?'':a('提交 KM 待确认','km','link'))
 if(!t.reason&&t.state!=='retired')actions+=a('停用','停用经验','link')
 return `<div class="pane method"><div class="row"><span class="pill">${esc(tag)}${t.previous?' · 修订版':''}</span>${t.card?b('查看来源','open:T'+t.card,'link','sheet'):''}</div><h2>${esc(t.topic)}</h2><p>${esc(t.body)}</p><div class="small">${t.reason?'助手自动提炼，尚未生效':esc(t.origin)+' · '+esc(t.time)+'　提供参考 '+t.refs+' 次　有用 '+t.positive+' / '+t.votes+' 次反馈'}${t.km?'　'+km[t.km]:''}</div>${t.feedback?`<p>最近反馈　${esc(t.feedback)}</p>`:''}<div class="tools">${actions}</div></div>`
 }).join('')||'<div class="empty pane">暂无符合条件的经验。完成任务、办结协助或退回修改时，助理会尝试提炼步骤。</div>'}</div>`
}
function km(){
 const pager=`<div class="tools"><small>${lib.matched} 条 · ${lib.page} / ${lib.pages} 页</small>${lib.page>1?b('上一页','page:-1'):''}${lib.page<lib.pages?b('下一页','page:1'):''}</div>`
 const tag=(name,key,n)=>b(name+' '+n,'tier:'+key,tier===key?'main':'ghost')
 const bars=tag('全部','all',lib.total)+tag('仅供参考','know',lib.total-lib.quotable)+tag('可引用','say',lib.quotable)
 return `<div class="methods library">${heading('KM 知识库',`同步缓存 ${lib.total} 条 · ${state.sync||'暂无同步时间'}`)}
 ${state.error||lib.error?'<p class="note">读取不完整，请核对登录账号和最后同步时间。</p>':''}
 <form class="compose" id="lookup"><input name="text" value="${esc(search)}" maxlength="100" placeholder="搜索全部知识的标题或正文" aria-label="知识搜索"><button class="main" aria-label="搜索">${ic('search')}</button></form>
 <div class="row"><div class="tools">${bars}</div>${pager}</div>
 <div class="private">服务器标记共享 ${lib.shared} 条 · 来源为候选导入 ${lib.imported} 条、链接任务 ${lib.linked} 条<br>共享标记不证明团队已收到。实际受众待控制台核实，暂停参考仅影响本人的助手。</div>
 <p class="small">本人可在此核对原文。仅供参考的内容不会直接引用到飞书。共享选择和团队库送达状态请在知识控制台核实。</p>
 ${lib.items.map((x,i)=>`<article class="pane method"><div class="row"><span class="small">${esc(x.kind)} · ${esc(x.source)} · ${esc(x.time)} · ${x.shared?'服务器标记共享 · 受众待核实':'个人'}</span><span class="pill">${x.cite?'可引用':'仅供参考'}</span></div>
 <h3>${esc(x.name)}</h3><p>${esc(x.body)}</p>
 <div class="row"><span class="small">查证 ${x.usage.查证||0} · 问答参考 ${x.usage.问答||0} · 执行参考 ${x.usage.执行||0} · 本人确认采用 ${x.usage.采用||0} · 不适用 ${x.usage.不适用||0}</span><div class="tools">${x.paused?'<b>已暂停参考</b>':b('围绕此主题派活','topic:'+i,'link','plus')}${b(x.paused?'恢复参考':'暂停参考','pause:'+i,'link')}</div></div>
 ${x.usage.不适用>=2?'<p class="note">这版知识已有多次不适用反馈，请核对适用条件、流程与系统支持。</p>':''}</article>`).join('')||'<div class="empty">没有匹配的知识，试试缩短关键词或选择全部。</div>'}
 ${lib.items.length>3?pager:''}</div>`
}
function evidence(t){
 if(!t.context||t.key[0]!=='T')return ''
 let result=''
 if(t.km_issue)result+='<div class="note">知识读取不完整，请核对资料。</div>'
 if(t.supplied?.length){
 result+=`<details class="pane"><summary>本轮提供了 ${t.supplied.length} 条 KM 参考 · 查看与反馈</summary><p class="small">提供参考不代表实际采用。反馈只记录本轮判断，不会改写原文。</p>
 ${t.supplied.map((x,i)=>`<div class="journal"><b>${esc(x.title)}</b> <span class="small">${x.rule?'准则':'资料'} · ${x.cite?'可引用':'仅供参考'} · ${esc(x.decision||'未评价')} ${esc(x.note)}</span>
 ${x.active?`<div class="tools">${b('查原文','source:'+i,'link')}${t.accepted||t.canReview||t.returned?b('确认采用','note:采用:'+i)+b('本次不适用','note:不适用:'+i):''}</div>`:''}</div>`).join('')}</details>`
 }
 if(t.accepted){
 const v=t.effect
 result+=`<div class="pane"><b>${v?(v.state==='verified'?'本人已核实效果':'效果待验证'):'交付已验收'}</b><p>${esc(v?.objective||'需要验证实际效果时，单独记录验收条件。')}</p><p>${esc(v?.evidence||'')}</p><div class="tools">${!v?b('跟踪效果','ask:跟踪效果'):((v.state==='pending'?b('记录复验结果','ask:效果已核实','main'):'')+b('继续验证','ask:继续验证'))}</div></div>`
 }
 return result
}
function render(){
 $('#error').textContent=alertText||(state.held?'已挂起或暂不可写，可以查看记录。':'')
 $('#top').innerHTML=`<div class="brand"><span class="logo">${ic('spark',22)}</span><b>我的助理</b></div><nav>${[['inbox','收件箱','tray'],['board','看板','chart'],['methods','工作经验','book'],['km','KM 知识库','sheet'],['settings','设置与连接','settings']].map(([id,n,icon])=>b(n+(id==='methods'&&state.growth.drafts+state.growth.revisit?' '+(state.growth.drafts+state.growth.revisit):''),'view:'+id,view===id?'on':'',icon)).join('')}</nav><div class="demo">${state.held?'只读':'本机个人空间'}</div>${b('','refresh','icon dim','reset','刷新记录')}`
 $('#app').innerHTML=view==='settings'?connections():view==='km'?km():view==='methods'?methods():inbox()
}


const dialogs={
 routeApprove:['确认这轮任务书并派发？','只批准执行。涉及外部系统或权限不明时将等待人工接手，结果由本人核对。'],
 routeReject:['不批准这项任务？','关闭本次审批，不向群里发言。'],
 routeTake:['确认由我接手？','会停止本轮待领提醒。需要你实际处理，不会自动打开 DSH 或替你回复。'],
 recordDelivery:['补记本人核对交付','请先在原会话核对摘要、收件人和附件，写明实际核对结果。记录仅本人可查，平台回执仍保留缺口，不重发，不代表对方验收。','核对依据与结果，4 至 600 字'],
 routeFinish:['记录我已办结','填写本人完成的工作和核对依据，本轮停止执行。只从你写的依据匹配通用经验草稿。仅本次可注明“仅本次”。不结束关联事项、不发送、不代替验收。','办结结果与核对依据'],
 routeAccept:['核对本轮结果？','确认你已检查本机结果和附件。未向原群发送，不代表业务问题已解决。'],
 assist:['新建关联的本人任务','仅下方文字作为新要求交给已配置的模型，允许参考时也会检索本人知识。请勿填写未授权资料。群消息、任务书和备注不自动带入。结果只在工作台交付。','请写明目标和允许使用的事实，例如，帮我整理直接购买入口的复验清单'],
 暂停参考:['暂停此版本的参考？','保留本人查阅。后续个人查证、问答和任务不再用此版本，待发交付将暂停。不会修改 KM 原文、团队共享或独立的工作经验。'],
 恢复参考:['恢复此版本的参考？','之后符合条件的问答和执行可再次参考。不会自动重发原交付。'],
 采用:['确认这条资料用于本次交付？','仅本人确认的采用会计入复用记录。'],
 不适用:['哪里不适用？','本次反馈不自动覆盖长期规则。','写下例外或不适用的条件'],
 跟踪效果:['跟踪业务效果','只在工作台跟踪，不自动催问他人。','例如，复验示例站原直接购买入口'],
 效果已核实:['记录复验结果','请说明核验的路径、证据和实际结果。','复验记录'],
 继续验证:['保留待验证事项','将此事放回需要我。临时方案不能证明原问题解决。','进展、待核对的问题'],
 draft:['本机草稿','仅供编辑、复制。依据状态起草，请核实内容，回原会话自行选择收件人。关闭即丢弃，不自动发送。','编辑草稿'],
 new:['交代新任务','可以说「这件事你全程跟进」，先核对原消息和范围。普通任务只在本机工作台交付。交代目标即可，线索核查会先查已授权的来源。仅限本地文件与分析，不会替你发消息。','描述目标、输入和交付格式'],
 follow:['记一件要跟进的事','未办结时只在工作台提示，不联系第三人。','等待供应商补齐发票'],
 method:['记录工作方法','先生成草稿，你确认后才可使用。','日本站对账｜退款按到账日统计'],
 watch:['提醒我复查','只在工作台提醒本人，关联当前任务。到期前已交付或已取消会停止提醒。','写下要核对的事'],
 alias:['给任务起简称','方便在列表里一眼认出、搜索这件事。仅本人本机可见，原题不变。清空可恢复。','例如，示例站结账复验（限 60 字）'],
 note:['写私人备注','记下做过的事或下次要确认什么。只存本机，不传给模型、群聊或 KM。清空可删除。','例如，已验证购物车，还要复测直接购买（限 600 字）'],
 handled:['只收起本轮提醒？','本轮移到「已处理」，同时结束这张卡的私人提醒。原任务仍按原状态运行，不代替验收、发消息或修改群任务。有新一轮或状态变化时会重新归类。'],
 reopen:['恢复跟进？','按原任务状态移回收件箱。需要定时复查时，请重新设置提醒。'],
 revise:['再做一版','保留原任务，按原要求与补充内容新建关联任务。不会自动复制旧文件，请附上必要数据。','请补充新的要求'],
 验收:['确认验收？','请先核对结果。这会记录你对本轮交付的认可。'],
 退回:['退回修改','保留原稿，不自动重跑。','需要补充哪些内容？'],
 办结退回:['办结退回','保留本轮退回记录，不计入验收通过。'],
 沉淀:['提炼经验','只写主题可以自动起草。也可填写主题｜做法。','写下可复用的主题'],
 完成跟进:['确认办结？','停止这件事的后续提醒。'],
 更新跟进:['更新跟进','会替换最近的进展说明。','现在进展如何？'],
 postpone:['调整时间','沿用原来的提醒渠道。'],
 save:['编辑经验草稿','确认内容及适用范围，再保存草稿。','主题｜做法'],
 ignore:['忽略建议','不会用于之后的工作。'],
 确认经验:['确认使用？','仅在本人私聊和本机任务中，命中时提交给当前模型。'],
 停用经验:['停用做法？','后续不再引用此版本。已提交给 KM 的记录需要在控制台单独处理。'],
 纠正经验:['纠正做法','旧版立即停用，新版待确认。','修改后的做法'],
 confirmKM:['确认使用并提交个人 KM？','允许本机按主题参考下方做法，并将该主题和做法提交个人 KM 待确认。不提交原会话或附件，不共享给团队。'],
 useful:['确认这条做法有用？','记录正向反馈。待复核的版本将恢复自动参考。'],
 negative:['哪里不适用？','将暂停自动参考并取消尚未发出的投稿。已提交 KM 的版本请另行复核。','原因'],
 km:['提交到个人 KM 待确认？','仅提交下方主题和做法，不包含任务全文或附件。不会自动共享给团队。']
}
function hide(){popup=null;$('#overlay').innerHTML=''}
function methodFeedback(t){
 return (t.methodKeys||[]).map(key=>{
  const m=state.methods.find(x=>x.key===key)
  if(!m||m.state!=='active'||m.revisit)return ''
  return '<div class="tools"><small>'+esc(m.topic)+'</small>'+b('有用','ask:useful:'+key,'link')+b('不适用','ask:negative:'+key,'link')+'</div>'
 }).join('')
}
function ask(op,key,material){
 const p=state.settings.permissions
 if((op==='new'||op==='revise'||op==='assist')&&!p.execute||['km','confirmKM'].includes(op)&&!p.submit){
  view='settings';render();toast('请先核对并开启对应权限。');return false
 }
 const [title,explain,hint]=dialogs[op]
 const item=key?array().find(r=>r.key===key):(['暂停参考','恢复参考'].includes(op)?material:null)
 const checkedSource=['routeFinish','recordDelivery'].includes(op)&&item&&!item.context?origin(item):null
 popup={op,item,material,request:crypto.randomUUID(),sourceVersion:checkedSource?.sourceVersion}
 const label=({handled:'确认收起提醒',routeFinish:'确认本人办结',recordDelivery:'保存本人核对记录',reopen:'恢复跟进',assist:'确认交给模型',new:'确认派活',km:'提交待确认',revise:'派发新版本',method:'保存草稿'})[op]||'确认'
 const initial=op==='alias'||op==='note'?item[op]:op==='watch'?(item.alias||item.title.slice(0,110)):op==='save'?item.topic+'｜'+item.body:op==='纠正经验'?item.body:op==='沉淀'?item.topic:''
 $('#overlay').innerHTML=`<div class="shade"><div class="modal pane" role="dialog" aria-modal="true"><div class="row"><h2>${title}</h2>${b('','close','icon','close','关闭')}</div>
 <p class="dim">${explain}</p>${item?`<p class="note" ${item.binding?'id="card-title"':''}>${esc(material?.title||(op==='postpone'?item.title+' · 原定 '+item.time:item.alias||item.title)||item.topic+'｜'+item.body)}</p>`:''}
 <form id="modalForm">
 ${checkedSource?.edited?`<p><a href="${esc(checkedSource.link)}" target="_blank" rel="noopener noreferrer">原消息有编辑，回飞书核对 ↗</a></p><label><input required type="checkbox" name="checkedEdit" value="yes"> 我已核对当前原文，仅补记本人的处理结果，不更新任务书或对外发送。</label>`:''}
 ${hint?`<textarea aria-label="${hint}" name="text" ${['alias','note'].includes(op)?'':'required'} maxlength="${({alias:60,note:600,watch:120,routeFinish:600,recordDelivery:600})[op]||1800}" placeholder="${hint}">${esc(initial)}</textarea>`:''}
 ${['follow','postpone','watch'].includes(op)?'<label class="flex">检查时间<input type="datetime-local" name="when" required></label>':''}
 ${op==='new'?b('先帮我找资料','lookupSources'):''}
 <div class="tools">${op==='draft'?b('关闭草稿','close'):'<button class="main">'+label+'</button>'+b('取消','close')}</div></form></div></div>`
 paintDialogTitle()
 $('#modalForm textarea, #modalForm input')?.focus()
}
async function submit(op,item,request,form,skipLookup=false){
 if(op==='draft')return
 const fields=item?{key:item.key,version:item.version}:{}
 if(popup?.sourceVersion){
  fields.sourceVersion=popup.sourceVersion
  fields.checkedEdit=form.get('checkedEdit')||''
 }
 let text=form.get('text')||''
 if(!skipLookup&&(op==='talk'||op==='new')&&text.trim()){
  const {intentPattern,cancelPattern}=caseData()
  if(op==='new'||(op==='talk'&&/跟进|协助/.test(text))){
   const previous=popup, guide=await caseCall('interpret',{text})
   if(popup!==previous||document.hidden)return
   if(guide.op)return guideCases(guide)
   if(intentPattern&&new RegExp(intentPattern).test(text)&&new RegExp(cancelPattern).test(text))return toast('这句话可能有条件或包含其他操作。请单独说明要跟进的事项，尚未派活。')
  }
  if(intentPattern&&new RegExp(intentPattern).test(text)&&!new RegExp(cancelPattern).test(text))return startCase(text)
 }
 if(op==='new'&&!skipLookup&&text.trim()){
  const previous=popup,d=await api('places',{op:'info'}),keys=d.sources.filter(s=>s.suggest).map(s=>s.key)
  if(popup!==previous||document.hidden)return
  if(keys.length){
    const found=await api('sourceSearch',{text,keys:keys.join(','),version:d.version,automatic:'yes'})
    if(popup!==previous||document.hidden)return
    return lookupSources(text,{...found,d,text,keys,request})
  }
 }
 if(op==='useful'||op==='negative'){text=op==='useful'?'有用':'无用 '+text;op='经验反馈'}
 const ans=await api(op,{...fields,material:popup?.material?.key||'',request,text,when:(form.get('when')||'').replace('T',' ')})
 hide()
 if(ans.proposal){
 if(!state||!item||!array().some(t=>t.key===item.key&&t.version===item.version))throw Error('记录已变化，请重新选择')
 if(ans.proposal==='discover')return investigate(item)
 if(ans.proposal==='resume'&&item.discovery&&(item.input.tracking||item.input.metric==='广告归因'||ans.suggested?.metric==='广告归因'))return investigate(item,ans.suggested?.site&&ans.suggested.start===ans.suggested.end&&ans.suggested.start?{site:ans.suggested.site,day:ans.suggested.start}:{})
 if(ans.proposal==='resume')return inputDialog(item,ans.text,ans.suggested)
 if(ask(ans.proposal,ans.proposal==='method'?null:(ans.key||item.key))===false)return
 if($('#modalForm textarea'))$('#modalForm textarea').value=ans.text||''
 if(ans.when)$('#modalForm [name=when]').value=ans.when.replace(' ','T')
 return
 }
 if(op==='handled'){opened=true;search=''}
 if(ans.key){selected=ans.key;opened=true;view='inbox';search=''}
 if(op==='沉淀')view='methods'
 await refresh(true)
 toast(ans.message)
}
async function file(index,preview){
 const t=current(),f=t.files[index]||{name:origin(t)?.files?.[index]}
 if(!f.name)throw Error('请重新核验原消息')
 const blob=await api('file',{key:t.key,version:t.version,index})
 if(preview){
 const text=/\.(csv|tsv|md|txt|json|log)$/i.test(f.name)?await blob.slice(0,48000).text():'此格式请下载后打开。'
 popup={op:'preview'}
 $('#overlay').innerHTML=`<div class="shade"><div class="modal pane" role="dialog"><div class="row"><b>${esc(f.name)}</b>${b('','close','icon','close','关闭')}</div><p class="dim">已核对文件摘要与大小，最多预览前 48 KB。</p><pre>${esc(text)}</pre>${b('下载','download:'+index,'main')}</div></div>`
 }else{
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=f.name;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),15000)
 }
}
async function run(action){
 const [op,v,k]=action.split(':')
 if(op==='learn')return learn(v)
 if(op==='case')return caseRun(v,k)
 if(op==='suggestSource'){
  const d=popup.d,s=d.sources[v]
  popup={op:'placeConfirm',d,kind:'add',changes:{op:'suggest',key:s.key,enable:s.suggest?'no':'yes'}}
  return sheet(s.suggest?'停止自动查找？':'新任务先在这里找资料？',`<p class="private">${esc(s.label)}</p>
   <p>本人在工作台确认新任务时，${s.suggest?'不再':'允许'}在本机匹配支持的文件名和正文${s.tree?'，包括允许进入的子目录':''}。只向你建议来源，未经你确认，内容不会交给模型、上传 KM 或发到飞书。</p>
   <div id="folderError" role="alert"></div><div class="tools">${b('取消','places')}${b('本人确认','saveFolder','main')}</div>`)
 }
 if(op==='withoutSource'){
   const result=popup.result
   return submit('new',null,result.request,new Map([['text',$('#sourceSearch textarea').value]]),true)
 }
 if(op==='businessCheck')return businessCheck()
 if(op==='connections')return openConnections()
 if(op==='accessTest'||op==='accessSave')return testConnection(op==='accessSave')
 if(op==='lookupSources')return lookupSources($('#modalForm textarea')?.value||'')
 if(op==='candidateFile')return viewMatch(Number(v))
 if(op==='previousResults')return lookupSources(popup.result.text,popup.result)
 if(op==='places')return folderHome(null,v)
 if(op==='chooseFolder')return chooseFolder(v)
 if(op==='pickFolder'){
  const pending=popup
  const path=(await api('places',{op:'pick'})).path
  if(path&&pending===popup)return reviewFolder(path)
  return
 }
 if(op==='topFolder')return reviewFolder(v==='drive'?'D:\\':v==='home'?'~':'~/'+v)
 if(op==='suggestFolder')return reviewFolder('~/FeishuAssistant')
 if(op==='editFolder')return chooseFolder(popup.kind,popup.changes.path)
 if(op==='reviewFolder')return reviewFolder($('#folderPath').value)
 if(op==='removeFolder'){const x=v==='work'?{key:'work',label:popup.d.work}:popup.d.sources[v];return folderRemove(x.key,x.label)}
 if(op==='saveFolder'){
  const pending=popup
  try{
   const d=await api('places',{...pending.changes,version:pending.d.version,confirm:'本人确认'})
   toast('文件夹设置已保存')
   return folderHome(d,pending.kind==='add')
  }catch(err){
   if(popup!==pending)return
   $('#folderError').textContent=err.message
   const button=$('[data-do="saveFolder"]')
   if(button)button.disabled=true
  }
  return
 }
 if(op==='browse')return browseFolder(Number(v))
 if(op==='subFolder')return browseFolder(popup.i,'',[popup.folder,popup.folders[v]].filter(Boolean).join('/'))
 if(op==='parentFolder')return browseFolder(popup.i,'',popup.folder.split('/').slice(0,-1).join('/'))
 if(op==='backToFolder')return browseFolder(popup.i,'',popup.folder)
 if(op==='readFolder')return readFolder(Number(v))
 if(op==='useExcerpt')return useExcerpt()
 if(op==='checkDirectory'){
  popup={op:'directory',version:state.settings.version}
  return sheet('我的额度与模型权限','<p>用当前连接核对模型目录、本人钱包和网关审计策略。不发送任务、聊天或文件，不调用模型生成内容。</p><small>只读取已保存的连接。更换密钥时，请先测试再保存。</small><div class="tools">'+b('开始核对','runDirectory','main')+b('取消','close')+'</div>')
 }
 if(op==='runDirectory'){
  const r=await api('directory',{confirm:'本人确认',version:popup.version,account:'yes'})
  const q=r.wallet,fmt=n=>n.toLocaleString('zh-CN')+' 点'
  const low=q&&(q.wallet_remaining<=0||(q.token_remaining!==null&&q.token_remaining<=0))
  const quota=q?`<div class="row"><span>个人钱包余额</span><b>${fmt(q.wallet_remaining)}</b></div>
   <div class="row"><span>本令牌剩余上限</span><b>${q.token_remaining===null?'随个人钱包':fmt(q.token_remaining)}</b></div>
   <small>按网关额度点显示。钱包与令牌同时限制使用，查询余额不预留额度。</small>
   ${low?'<p class="warn">额度已用尽。请联系管理员核对额度和重置安排，重新扫码不会补发。</p>':''}`:
   `<p class="warn">个人余额暂未核实</p><small>${esc(r.notice)} 请向管理员核对个人钱包。仅凭模型目录无法判断余额。</small>`
  const audit=q?'此网关代理报告已启用敏感检测执行模式。审计记录归属、型号、用量和风险，不保存提示正文或预览。其他服务的留存以公司告知为准。':'此入口未确认审计范围。发给模型的内容可能被公司网关留存。请核对公司政策，只发送必要片段。'
  const models=r.available.map(m=>`<div class="diagnosis"><b>${esc(m)}</b><br><small>${r.limits[m]?'最大输入 '+r.limits[m].toLocaleString('zh-CN')+' tokens':'网关未提供输入上限'}</small></div>`).join('')
  return sheet('我的额度与模型权限',quota+`<h3>已匹配 ${r.available.length} 个批准型号</h3>${models}
   ${r.missing.length?'<p class="warn">当前目录未列出 '+esc(r.missing.join('、'))+'，请重新选择或联系管理员。</p>':''}
   <h3>数据与审计</h3><p>${audit}</p><small>核对时间 ${new Date().toLocaleTimeString('zh-CN')} · 本次未测试生成</small>
   <div class="tools">${b('重新核对','runDirectory')}${b('关闭','close','main')}</div>`)
 }
 if(op==='discover')return investigate(current())
 if(op==='askSource'){
  const t=popup.item
  $('#overlay').innerHTML=inputPane('允许同产品自动查证 30 天？',`<p>仅在你从本人工作台或飞书本人私聊发起 ${esc(t.input.product)} 线索核查时，按需核对 ${esc(t.discovery.card)} 所在群近 21 天相关消息、关联文档和市场表、对应本机广告日报和专用汇总。每次重新验证权限，保留本人查证摘要。</p><p>不定时扫描、不发消息、不共享。可随时在设置与连接停止。</p><div class="tools">${b('确认授权 30 天','grantDiscovery','main')+b('取消','close','link')}</div>`)
  return
 }
 if(op==='removeSource'){
  popup={op,fields:{source:v}}
  $('#overlay').innerHTML=inputPane('停止自动查证？','<p>原任务和交付记录保留。新任务需要重新关联并授权。</p>'+b('停止自动查证','forgetDiscovery','main')+b('取消','close','link'))
  return
 }
 if(['grantDiscovery','resumeDiscovery','forgetDiscovery'].includes(op)){
  const result=await api(op,{...popup.fields,request:crypto.randomUUID(),confirm:'本人确认'})
  hide();await refresh(true);toast(result.message);return
 }
 if(op==='supply')return inputDialog(current())
 if(op==='confirmInput'){
  const {fields,item}=popup
  const ans=await api('resume',{...fields,confirm:'本人确认'})
  selected=item.key;hide();await refresh(true);toast(ans.message);return
 }
 if(op==='editInput'){const {form}=popup;$('#overlay').replaceChildren(form);return}
 if(op==='forget'){
  const d=state.datasets.find(x=>x.id===v)
  if(!d)return toast('这份汇总已变化，请刷新后核对')
  popup={op,request:crypto.randomUUID(),source:d.id}
  $('#overlay').innerHTML=inputPane('移除已授权的日汇总？',`<p>${esc(d.label)}</p><p>停止用于之后的核查。已经交付的结果和备份会保留。</p>${b('确认移除','confirmForget','main')}${b('取消','close','link')}`)
  return
 }
 if(op==='confirmForget'){
  const {request,source}=popup
  const result=await api('forgetDataset',{request,source,confirm:'本人确认'})
  hide();await refresh(true);toast(result.message);return
 }
 if(op==='models')return modelDialog(await api('models'))
 if(op==='applyModels')return confirmModels(v==='reset')
 if(op==='check'){
   health=null
   const result=await api('check')
   if(result.stage==='login')return recovery('login')
   if(result.stage){render();toast('自检暂时不可用，请检查飞书客户端或网络后重试。');return}
   health=result
   await refresh(true)
   if(state)toast('自检完成，请查看账号与服务')
   return
 }
 if(op==='draftReply'){const form=new FormData();form.set('text','帮我起草回复');return submit('talk',current(),crypto.randomUUID(),form)}
 if(op==='verify'){clearSources();paintSources();return verifySources(true)}
 if(op==='change')return change(v,k)
 if(op==='savePermission')return savePermission(popup)
 if(op==='finish')return savePermission({key:'finish',val:'on',version:state.settings.version})
 if(op==='template'){ask(state.settings.permissions.execute?'new':'draft');$('#modalForm textarea').value=state.settings.templates[state.settings.role][2];return}
 if(op==='close')hide()
 if(op==='view'){if(!['board','inbox'].includes(v))clearSources();view=v;search='';page=1;tier='all';opened=false;await refresh(true)}
 if(op==='page'||op==='tier'){if(op==='tier'){tier=v;page=1}else page+=Number(v);await refresh(true);window.scrollTo(0,0)}
 if(op==='pause'){const x=lib.items[Number(v)];ask(x.paused?'恢复参考':'暂停参考',null,{...x,title:x.name})}
 if(op==='topic'){if(ask('new')===false)return;$('textarea').value=lib.items[Number(v)].name+'，';$('textarea').focus()}
 if(op==='source'){search=current().supplied[Number(v)].title;view='km';page=1;tier='all';await refresh(true)}
 if(op==='note')ask(v,selected,current().supplied[Number(k)])
 if(op==='open'){selected=v;opened=true;if(view!=='board')view='inbox';render();window.scrollTo(0,0)}
 if(op==='back'){opened=false;render()}
 if(op==='refresh'){
  clearSources();paintSources()
  if(locked){
   try{await refresh(true)}catch{recovery('unavailable')}
  }else await refresh(true)
 }
 if(op==='reuse'){const method=state.methods.find(x=>x.key===v);if(ask('new')===false)return;$('textarea').value=method.topic+'，';$('textarea').focus()}
 if(op==='ask')ask(v,k||(['new','method','follow'].includes(v)?null:selected))
 if(op==='download'||op==='preview')await file(v,op==='preview')
}
async function guard(fn){
 if(busy)return
 busy=true
 let failed=false
 try{await fn()}catch(err){failed=true;toast(err.message)}
 finally{busy=false}
 if(failed&&!popup&&!locked){
  const input=$('#talk input'),draft=input?.value,key=selected
  await refresh(true)
  if(draft&&state&&selected===key&&$('#talk input'))$('#talk input').value=draft
 }
}
document.addEventListener('click',e=>{let x=e.target.closest('[data-do]');if(x)guard(()=>run(x.dataset.do))})
document.addEventListener('input',e=>{
 if(popup?.op==='connections'&&$('#tested')){$('#tested').innerHTML='';popup.proof=null}
 if(popup?.op==='lookupSources'&&$('#hits')){$('#hits').innerHTML='';popup.result=null}
 if(e.target.id==='filter'){search=e.target.value;$('#list').innerHTML=list()}})
document.addEventListener('keydown',e=>{if(!busy&&e.key==='Escape')hide()})
document.addEventListener('submit',e=>{
 e.preventDefault()
 const form=new FormData(e.target)
 if(e.target.id==='sourceSearch')guard(()=>findSources(form))
 if(e.target.id==='findFolder')guard(()=>browseFolder(popup.i,form.get('term'),popup.folder))
 if(e.target.id==='excerptJob')guard(async()=>{
  const result=await api('withExcerpt',{...popup.fields,request:popup.request,text:form.get('text')})
  hide();selected=result.key;opened=true;view='inbox';search='';await refresh(true);toast(result.message)
 })
 if(e.target.id==='investigate')guard(()=>investigate(popup.item,Object.fromEntries(form)))
 if(e.target.id==='inputForm')guard(()=>previewInput(form))
 if(e.target.id==='lookup'){page=1;search=form.get('text');guard(()=>refresh(true))}
 if(e.target.id==='caseQuery')return guard(()=>caseRun('interpret'))
 if(e.target.id==='modalForm')guard(()=>submit(popup.op,popup.item,popup.request,form))
 if(e.target.id==='talk')guard(async()=>{
  const input=e.target.querySelector('input')
  await submit('talk',current(),crypto.randomUUID(),form)
  if(input.value===form.get('text'))input.value=''
 })
})
''' + case_view.JS + growth_view.JS + r'''
refresh(true)
setInterval(async()=>{
 if(document.hidden||busy)return
 return refresh()
},8000)
document.addEventListener('visibilitychange',()=>{
 if(document.hidden){if(['case','learning','excerpt','excerptJob','browse','lookupSources','connections','businessCheck'].includes(popup?.op))hide();clearSources();paintSources()}
 else if(!busy)refresh()
})
window.addEventListener('pagehide',()=>{if(['case','learning'].includes(popup?.op))hide();clearSources();paintSources()})

'''

CSS += case_view.CSS + growth_view.CSS
