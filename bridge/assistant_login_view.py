"""Offline first-run front end. No third-party script, URL token or analytics."""
HTML='''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>连接个人助理</title><link rel="stylesheet" href="/style.css"><script defer src="/ui.js"></script></head>
<body><main><small>飞书助理　/　首次连接</small><section id="content">正在检查本机连接…</section>
<p id="status" role="status"></p></main></body></html>'''
CSS='''*{box-sizing:border-box}body{margin:0;color:#1f293b;background:#f4f6fb;font:15px/1.7 -apple-system,sans-serif}main{max-width:540px;margin:5vh auto;background:white;border-radius:21px;padding:28px;box-shadow:0 9px 34px #29366b0c}
h1{font-size:25px;margin:12px 0}p,small{color:#56637b;overflow-wrap:anywhere}label{display:block;font-weight:550;margin:15px 0}input,select,button{font:inherit;border-radius:10px;padding:10px 13px;width:100%;border:1px solid #ccd2e3;margin-top:4px}button{background:#5044df;border:0;color:white;cursor:pointer;font-weight:600}button:disabled{opacity:.5}summary{color:#4236b4;cursor:pointer}img{width:225px;max-width:100%;display:block;margin:auto}#status{background:#eef1ff;border-radius:10px;padding:11px}#status:empty{display:none}a{color:#483bce}'''
JS=r"""
const $=s=>document.querySelector(s), key=location.hash.slice(1), target=$('#content')
history.replaceState(null,'','/')
let proof=''
async function api(op,fields={}){
 const r=await fetch('/api',{method:'POST',headers:{Authorization:'Bearer '+key,'Content-Type':'application/json'},
 body:JSON.stringify({op,confirm:'本人确认',...fields})})
 const obj=await r.json()
 if(!r.ok)throw Error(obj.error||'连接已失效，请重开向导。')
 return obj
}
function message(t){$('#status').textContent=t}
function done(){
 target.innerHTML='<h1>连接已核对</h1><p>请返回安装窗口，确认本人的账号与使用范围。开启后再选择工作区和资料，发送与文件外发默认关闭。</p>'
 message('')
}
async function begin(){
 const {origin}=await api('info')
 if(origin){
  target.innerHTML='<h1>用飞书连接个人助理</h1><p id="domain"></p><p>使用本人账号和公司分配的模型额度。公司服务将处理登录和模型请求，网关记录归属、用量与风险。扫码不授权读取电脑文件，也不会重置额度。请在自己的电脑上操作，不要转发二维码或配对码。</p><button id="pair">用飞书登录</button><div id="scan"></div>'
  $('#domain').textContent=origin
 }else{
  target.innerHTML=`<h1>连接本人的公司网关</h1><p>此安装包未连接统一登录服务。使用分配给你的个人 Key，已有飞书应用可直接复用。</p>
  <form id="direct" autocomplete="off">
  <label>API Base URL<input name="url" placeholder="https://模型网关地址/v1" type="url" required></label>
  <label>个人 API Key<input name="key" type="password" required autocomplete="new-password"></label>
  <details><summary>公司内网证书与居家访问</summary><p>在家请先连接公司 Tailscale。证书仅供本机助理调用网关，不改操作系统。向管理员核对指纹。</p><input type="file" id="ca" accept=".pem,.crt"><input name="pin" placeholder="证书 SHA-256"></details>
  <button id="catalog" type="button">连接并获取可用模型</button><div id="options"></div></form>`
 }
}
document.addEventListener('click',async e=>{
 const button=e.target.closest('button');if(!button)return
 e.preventDefault();button.disabled=true;message('正在核对，请稍候…')
 try{
  if(button.id==='pair'){
   const data=await api('begin')
   $('#scan').innerHTML='<img alt="请用飞书扫描"><a target="_blank" rel="noreferrer">或在浏览器内登录飞书</a><label>登录后显示的 6 位配对码<input id="code" inputmode="numeric" maxlength="6"></label><button id="claim">确认绑定这台电脑</button>'
   $('#scan img').src='data:image/png;base64,'+data.qr
   $('#scan a').href=data.url
   button.textContent='重新获取二维码';message('扫码后请核对应用与权限，二维码 5 分钟有效。')
  }else if(button.id==='claim'){
   await api('claim',{pin:$('#code').value.trim()});done()
  }else{
   const form=$('#direct')
   if(!form.reportValidity()){message('请填写必需项。');return}
   const fields=Object.fromEntries(new FormData(form)), file=$('#ca').files[0]
   if(file&&file.size>16384)throw Error('仅支持 16 KiB 以内的 PEM 公司证书。')
   fields.pem=file?await file.text():''
   if(button.id==='catalog'){
    const data=await api('catalog',{url:fields.url,key:fields.key,pem:fields.pem,pin:fields.pin})
    proof=data.proof
    $('#options').innerHTML='<label>默认模型<select name="default"></select></label><details><summary>首次配置飞书应用 · 仅限授权管理员</summary><p>仅在新账号配置已有独立应用，统一登录用户不需要输入。请勿填入企业共享密钥。</p><label>飞书 App ID<input name="app" placeholder="cli_…"></label><label>App Secret<input type="password" name="secret" autocomplete="new-password"></label></details><p>继续后由本人在飞书批准访问。密钥仅交给本机连接工具。</p><button id="save">确认并登录飞书</button>'
    for(const id of data.models)$('#options select').add(new Option(id,id))
    message('连接成功，共 '+data.models.length+' 个可用型号。')
   }else{
    await api('save',{...fields,proof});done()
   }
  }
 }catch(err){message(err.message)}
 finally{button.disabled=false}
})
document.addEventListener('submit',e=>e.preventDefault())
begin().catch(err=>message(err.message))
"""
