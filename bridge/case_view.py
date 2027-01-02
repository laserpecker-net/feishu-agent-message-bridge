"""Local-only case controls. No external send action or persisted browser data."""
CSS = r'''
.cases{margin:0 0 18px;padding:16px 20px}.caseRow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:10px 0}
.caseRow>button:first-child{max-width:100%;white-space:normal;overflow-wrap:anywhere;text-align:left}
.caseList{max-height:42vh;overflow:auto}.caseBox{line-height:1.65;overflow-wrap:anywhere}
.caseBox h3{margin:18px 0 5px;font-size:15px}.caseBox p{margin:7px 0;white-space:pre-wrap}
.caseBox :is(input:not([type=radio]):not([type=checkbox]),textarea,select){width:100%;display:block;border:1px solid #cfd6e4;padding:10px;border-radius:9px;margin:6px 0 12px;box-sizing:border-box;font:inherit;color:inherit;background:white}
.caseBox :is(input[type=radio]){width:auto;margin-right:6px}.caseBox input[type=checkbox]{display:inline;width:auto;margin-right:7px}.caseBox label{display:block;margin:10px 0}
.caseBox .pick{display:block;background:#f3f6fc;color:#273450;border:1px solid transparent;padding:12px;width:100%;white-space:normal;text-align:left;line-height:1.55;overflow-wrap:anywhere;margin:6px 0}
.caseBox .pick:hover{border-color:#5650d3}.caseBox small,.cases small{color:#536585}.caseBox a{color:#4846c0}.caseBox details{border-top:1px solid #dddfea;padding:10px 0}
.caseBox [hidden]{display:none!important}
.caseWarn{padding:10px;background:#fff5e5;color:#8b4906;border-radius:8px}.caseDraft{padding:13px;background:#f0f6ff;border-radius:10px}
@media(max-width:700px){.cases{padding:12px}.caseRow{gap:6px}.caseBox .tools{flex-wrap:wrap}}
'''
JS = r'''
function caseCall(op,args={}){
 const stamp=caseData().intentStamp
 const intent=stamp&&['start','dismiss','pause','close','recheckRead'].includes(op)?{intentStamp:stamp}:{}
 return api('case',{op,...intent,...args})
}
const caseData=()=>state.cases||{items:[],intent:''}
function casePanel(){
 const {intent,items}=caseData()
 if(!intent&&!items.length)return ''
 const row=i=>{
  const parts=[i.modeName,i.result]
  if(i.mode==='auto'&&i.rounds)parts.push('第 '+i.rounds+' 轮')
  if(i.notice)parts.push(i.notice)
  if(i.nextAction)parts.push('下一步 '+i.nextAction)
  else if(!i.notice)parts.push(i.last?'上次检查 '+i.last:'等待首次检查')
  if(i.scanAt)parts.push('下次检查 '+i.scanAt)
  const meta=parts.filter(Boolean).map(v=>esc(v)).join(' · ')
  return `<div class="caseRow">${b(i.title,'case:show:'+i.id,'link')}<span class="badge s${i.count||i.due||i.notice?0:1}">${esc(i.label)}</span>
  <small>${meta}${i.jobs.length?' · 关联任务 '+i.jobs.length:''}${i.mode==='auto'?' · 结果仅本机，未发送，未证实业务恢复'+(i.jobs.length?' · 可打开任务卡验收':''):''}</small></div>`
 }
 const recent=items.filter(i=>i.state==='active'),past=items.filter(i=>i.state!=='active')
 return `<section class="pane cases"><b>飞书协助</b>　<small>只在本机跟进，不自动给同事发消息</small>
 ${intent?`<p>${esc(intent)}</p>${caseData().guidance?.op?b('核对已有跟进','case:guide','main'):b('选择同事与原消息','case:new','main')}${b('忽略','case:dismiss','link')}`:''}
 ${recent.length?'<form id="caseQuery" class="caseRow"><input class="flex" name="text" maxlength="180" required aria-label="指挥已有跟进" placeholder="问进展，或说「购买异常再核查一次」">'+b('查找跟进','case:interpret','ghost')+'</form>':''}
 ${recent.map(row).join('')}${past.length?`<details><summary>已暂停、到期或办结 · ${past.length}</summary>${past.map(row).join('')}</details>`:''}</section>`
}
function caseSheet(title,html){
 sheet(title,'<div class="caseBox">'+html+'</div>')
}
function caseReadProfiles(){
 const list=caseData().diagnostics
 return Array.isArray(list)?list.filter(d=>d&&typeof d.key==='string'&&d.key):[]
}
function caseReadForm(prefix){
 const list=caseReadProfiles()
 if(!list.length)return `<div class="caseDraft"><b>后台只读核查（可选）</b>
 <p>暂无可用的只读来源。请检查接收及执行权限、站点登记和业务日。本次可继续原模式。</p></div>`
 const expanded=list.length>8&&list.every(x=>x.site&&x.date)
 const sites=expanded?[...new Set(list.map(x=>x.site))]:[]
 const sitePicker=expanded?`<label>后台只读核查（可选）<select id="${prefix}Site"><option value="">不启用（默认）</option>${sites.map(s=>`<option value="${esc(s)}">${esc(s)}</option>`).join('')}</select></label>`:''
 const opts=expanded?'':caseOptions(list)
 return `${sitePicker}<label id="${prefix}DateRow" ${expanded?'hidden':''}>${expanded?'选择业务日':'后台只读核查（可选）'}<select id="${prefix}Profile"><option value="">${expanded?'请选择日期':'不启用（默认）'}</option>${opts}</select></label>
 <small>可选来源包括 Shopify 订单总数、Meta 广告归因购买和 Pixel 统计。固定授权业务日，另查最近任意活动。每轮最多两次模型调用，使用个人额度。</small>
 <div id="${prefix}Scope" hidden>
 <p id="${prefix}Description"></p>
 <label id="${prefix}ConsentRow"><input type="checkbox" id="${prefix}Consent"> 同意本机随此事项查上述汇总，并将本次和前次汇总及缺口交公司模型分析</label>
 <div id="${prefix}Gateway" hidden></div>
 <div id="${prefix}ManagerRow" hidden><label><input type="checkbox" id="${prefix}Manager"> 接口缺购买统计时，允许用本机 ego 浏览器当前登录身份查看这个数据源的购物图表</label>
 <small>会新开独立页面，可能显示默认日期和相邻日期。仅提取本业务日分端汇总。请先核对浏览器登录身份。</small></div>
 <div id="${prefix}CompareRow" hidden><label><input type="checkbox" id="${prefix}Compare"> 网站购买缺字段时，额外查同组广告账户的对照期</label>
 <div id="${prefix}Period" hidden><small>仅广告汇总。限业务日前 60 天，最多 31 天。</small>
 <label>对照开始<input type="date" id="${prefix}From"></label><label>对照结束<input type="date" id="${prefix}To"></label></div></div>
 <label id="${prefix}RecheckRow">复验时机<select id="${prefix}Recheck"><option value="0">随本轮或新线索取数</option><option value="60">距最近核查一小时后额外复验一次</option></select></label>
 <small>只读证据不能证明业务已恢复。可单独撤销，恢复不重授。对照与网页核查遵循同一轮次限制。</small></div>`
}
function caseOptions(list){
 return list.map(d=>`<option value="${esc(d.key)}">${esc(d.label||d.key)}${!d.site&&d.tools?'（'+esc(d.tools)+'）':''}</option>`).join('')
}
function caseBindRead(prefix){
 const get=n=>$('#'+prefix+n),p=get('Profile'),site=get('Site')
 if(!p)return
 const sync=()=>{
  const info=caseReadProfiles().find(x=>x.key===p.value)
  get('Scope').hidden=!info
  for(const n of ['Consent','Manager','Compare'])get(n).checked=false
  get('Period').hidden=true
  get('Recheck').value='0'
  const box=get('Gateway')
  box.hidden=!info?.gateway
  box.innerHTML=info?.gateway?'<b>允许核对哪些网关汇总？</b><small>仅查询所选日期的汇总。每项每轮至多一次，工具变更将停止该项。GA4 使用属性日历日。</small>'+
   Object.entries(info.gateway.names).map(([key,title])=>`<label><input type="checkbox" value="${esc(key)}" data-proof="${esc(info.gateway.proofs[key])}"> ${esc(title)}</label>`).join('')+
   '<label>勾选的汇总<select data-frequency><option value="needed">按问题补查</option><option value="each">每轮都核对（包括复验）</option></select></label>':''
  get('ManagerRow').hidden=!info?.pageZone
  get('CompareRow').hidden=!info?.ads
  get('Description').textContent=(info?.tools||'')+(info?.pageZone?'。网页按 '+info.pageZone+' 选日期后换算至本站时区。':'')
  for(const n of ['From','To']){
   const el=get(n);el.value=''
   if(info?.date){
    const day=Date.parse(info.date+'T00:00:00Z')
    el.min=new Date(day-60*86400000).toISOString().slice(0,10)
    el.max=new Date(day-86400000).toISOString().slice(0,10)
   }
  }
 }
 if(site)site.addEventListener('change',()=>{
  p.innerHTML='<option value="">请选择日期</option>'+caseOptions(caseReadProfiles().filter(x=>x.site===site.value))
  get('DateRow').hidden=!site.value
  sync()
 })
 get('Compare').addEventListener('change',()=>{get('Period').hidden=!get('Compare').checked})
 p.addEventListener('change',sync);sync()
}
function caseReadArgs(prefix){
 const get=n=>$('#'+prefix+n),p=get('Profile')
 if(get('Site')?.value&&!p?.value)return {error:'请选择要核查的业务日。'}
 if(!p||!p.value)return {}
 if(!get('Consent').checked)return {error:'请先勾选同意后台只读核查，再提交授权。'}
 const args={readProfile:p.value,readConsent:'yes',recheck:get('Recheck').value==='60'?'60':'0'}
 const box=get('Gateway'),selected=[...(box?.querySelectorAll('input:checked')||[])]
 const each=box?.querySelector?.('[data-frequency]')?.value==='each'
 if(each&&!selected.length)return {error:'请选择每轮都要核对的网关汇总。'}
 if(selected.length){
  args.gatewayConsent=selected.map(x=>x.dataset.proof).join(',')
  args.gatewayKeys=selected.map(x=>x.value).join(',')
  if(each)args.gatewayEach='yes'
 }else if(caseReadProfiles().find(x=>x.key===p.value)?.gatewayOnly)return {error:'请勾选允许核查的业务汇总。'}
 if(get('Manager')?.checked)args.managerConsent='yes'
 if(get('Compare')?.checked){
  const fromDay=get('From').value,toDay=get('To').value
  if(!fromDay||!toDay||fromDay>toDay)return {error:'请选择完整的广告对照起止日期。'}
  Object.assign(args,{compareConsent:'yes',fromDay,toDay})
 }
 return args
}
function caseDiagBlock(i,active){
 if(i.mode!=='auto'||!active)return ''
 const d=i.diagnostic
 if(!d&&i.atLimit)return ''
 const body=d?`<p><b>${esc(d.label)}</b>　${d.active?(i.atLimit?'已达轮次上限':d.available===false?'读取受阻':'进行中'):'已到期或已停止'}</p><p>${esc(d.next)}</p><p>${esc(d.evidence)}</p><small>只读证据不能证明业务已恢复。撤销后后台授权失效，恢复不重授。</small>`
  :'<p>未启用。可单独授权读取已登记站点的固定授权业务日数据，不影响原跟进。</p>'
 const more=d?.active&&!i.atLimit&&d.available&&!(i.jobs||[]).some(x=>['open','running'].includes(x.state))?b('重新核查','case:recheckRead','main'):''
 return `<div class="caseDraft"><b>后台只读核查（可选）</b>${body}<div class="caseRow">${more}${d&&d.active?b('撤销只读核查','case:revoke','link'):i.atLimit?'':b(d?'已到期，重新授权只读核查':'授权后台只读核查','case:diagnose')}</div></div>`
}
function caseNameOf(text){
 const t=String(text||'')
 const lead=t.replace(/^(?:(?:请|麻烦|帮我|帮忙|给我|你)\s*)+/,'').replace(/^(?:全程|持续|一直)?地?(?:跟进|跟踪|关注|盯着|盯一下|留意)/,'')
 return lead.match(/^\s*((?!(?:这件事|这个|那个|它|他|她))[\u4e00-\u9fa5]{2,4}?)(?:这个|的)/)?.[1]||''
}
function caseGoalOf(text){
 let s=String(text||'').trim()
 s=s.replace(/^(?:(?:请|麻烦|帮我|帮忙|给我|你)\s*)+/,'')
 s=s.replace(/^(?:全程|持续|一直)?(?:地)?(?:跟进|跟踪|关注|盯着|盯一下|留意)[，,：:]?\s*/,'')
 s=s.replace(/[，,]?\s*(?:请)?(?:你)?(?:全程|持续|一直)?(?:地)?(?:跟进|跟踪|关注|盯着|盯一下|留意)[^。！？]*$/,'')
 s=s.replace(/[，,]?\s*(?:直到|一直到)?(?:解决|办完|处理好|有结果)[^。！？]*$/,'')
 s=s.replace(/[。！？]+$/,'').trim()
 return s||String(text||'').trim()
}
function startCase(original=''){
 const raw=original||(caseData().guidance?.op?'':caseData().intent)
 const words=caseGoalOf(raw)
 const target=caseNameOf(raw)
 popup={op:'case',words}
 caseSheet('跟进一件飞书上的事',`<p>先选同事，再选原始需求。确认后，工作台会单独跟进这件事。</p>
 <label>想让助手帮你做什么？<textarea id="caseWords" rows="3" maxlength="320" placeholder="例如，帮我跟进广告事件异常，明早复核购买归因。">${esc(words)}</textarea></label>
 <label>同事姓名或飞书会话链接<input id="caseName" value="${esc(target)}" placeholder="留空可选内部私聊"></label>
 ${b('查找同事','case:people','main')} <small>只读取内部会话目录，选中后才看该私聊近 3 天消息。</small><div id="people"></div>`)
}
function guideCases(g){
 const names={pause:'暂停跟进',finish:'结束跟进',progress:'查看进展',recheck:'重新核查'}
 popup={op:'case',guide:g}
 const rows=g.choices.map(x=>{
  const i=caseData().items.find(i=>i.id===x.id&&i.revision===x.revision)
  if(!i)return '<p>事项已更新，请刷新后重新选择。</p>'
  const canRead=i.diagnostic?.active&&i.diagnostic.available&&!i.atLimit&&!i.jobs.some(j=>['open','running'].includes(j.state))
  const allowed=g.op!=='progress'&&(g.op!=='recheck'||canRead)
  const next=g.op==='recheck'&&!canRead?'请先在详情核对后台授权、在途任务及剩余次数。':''
  return `<div class="caseDraft"><b>${esc(i.title)}</b><p>${esc(x.stage)} · ${esc(i.modeName)}　${esc(i.nextAction||'')}</p><small>${esc(next)}</small>
  <div class="caseRow">${b('查看详情','case:show:'+i.id)}${allowed?b(names[g.op]+'…','case:choose:'+i.id,'main'):''}</div></div>`
 }).join('')
 return caseSheet(names[g.op],(rows?'<p>请确认对应的事项。还没有执行操作。</p>'+rows:'<p>没有匹配的有效跟进。请用原目标的关键词再试，或在收件箱选择「跟进飞书」。未派活。</p>')+b('关闭','close'))
}
async function caseRun(op,key){
 if(op==='interpret'){
  const form=$('#caseQuery'),text=form.elements.text.value.trim()
  if(!text)return toast('请写下原目标的关键词和需要的操作。')
  const g=await caseCall('interpret',{text})
  if(document.hidden||!form.isConnected||form.elements.text.value.trim()!==text)return
  if(!g.op)return toast('请说清要查看进度、再核查、暂停或结束哪项跟进。未派活。')
  return guideCases(g)
 }
 if(op==='guide')return guideCases(caseData().guidance)
 if(op==='choose'){
  const g=popup.guide
  const i=caseData().items.find(i=>i.id===key&&g.choices.some(x=>x.id===key&&x.revision===i.revision))
  if(!i)throw Error('事项已更新，请重新选择。')
  popup={op:'case',i,stamp:{id:i.id,revision:i.revision}}
  if(g.op==='pause'){
   popup.next='pause'
   return caseSheet('暂停这个跟进？','<b>'+esc(i.title)+'</b><p>暂停后停止跟进并撤销后台授权。恢复时不补读暂停期消息。</p>'+b('取消','close')+b('确认暂停','case:apply','main'))
  }
  return caseRun(g.op==='finish'?'close':'recheckRead')
 }
 if(op==='new')return startCase()
 if(op==='dismiss'){await caseCall('dismiss');return refresh(true)}
 if(op==='job'){hide();selected='T'+key;view='inbox';opened=true;search='';return refresh(true)}
 const prev=popup
 if(op==='people'){
  const d=await caseCall('people',{term:$('#caseName').value})
  if(popup!==prev||document.hidden)return
  $('#people').innerHTML='<div class="caseList">'+(d.choices.map(p=>`<div class="caseRow">${b(p.name,'case:pick:'+p.key)} <a rel="noreferrer" target="_blank" href="${esc(p.link)}">核对会话 ↗</a></div>`).join('')||'<p>没有匹配的内部私聊。请核对姓名或粘贴会话链接。</p>')+'</div>'+(d.more?'<small>还有其他同事，请输入姓名缩小范围。</small>':'')
  return
 }
 if(op==='pick'){
  const words=$('#caseWords').value
  const d=await caseCall('preview',{key})
  if(popup!==prev||document.hidden)return
  popup={op:'case',words,d,key}
  return caseSheet('选择原始需求 · '+d.name,`<p>请选择与你交代的事情相关的那一条。不会读取其他同事的聊天。</p>
    <div class="caseList">${d.messages.map((m,i)=>b(m.time+'　'+m.text,'case:anchor:'+i,'pick')).join('')||'近三天没有对方发来的可选消息。'}</div>`)
 }
 if(op==='anchor'){
  const m=prev.d.messages[Number(key)]
  popup.ref=m.ref
  const candidate=prev.words.replace(prev.d.name+'的','').replace(prev.d.name+'这个','').trim()
  const goal=(!candidate||/^(这件事|这个问题|这个事情|消息|回复)$/.test(candidate))?(m.suggestion||''):candidate
  caseSheet('确认跟进范围',`<b>${esc(prev.d.name)} · ${esc(m.time)}</b><p class="caseDraft">${esc(m.text)}</p>
  <label>这次要解决什么？<textarea id="goal" rows="2" maxlength="320" placeholder="请确认具体目标">${esc(goal)}</textarea></label>
  <label>关联词（可选）<input id="keyword" maxlength="32" placeholder="例如 CA 购买归因"></label>
  <small>只自动关联明确引用或唯一命中关联词的来信。其他消息由你选择，图片附件回飞书查看。</small>
  <label>跟进方式<select id="caseMode"><option value="watch">仅提醒我 · 不使用模型</option><option value="auto">自主跟进 · 有限核查，最多 6 轮</option><option value="external">已有 DSH 在办 · 只看更新，不重复派活</option><option value="draft">自动拟答 · 使用本人模型额度</option></select></label>
  <small>未来 7 天定期检查该私聊。「自动拟答」向公司模型提供目标、原始需求和近期关联文字，最多 3 次。两种模型模式均使用本人额度。附件请回飞书核对，业务系统或外发须本人操作，可随时暂停。</small>
  <div id="autoScope" class="caseDraft" hidden><b>自主跟进授权范围</b>
  <p>只在未来 7 天内，检查本人确认的原始需求和明确关联文字里的有限核查信号。这些原文只作资料，不能当作工具指令。默认向公司模型提交本人目标、核查信号和上轮涉及的核查项，可按设置参考 KM 和已确认的个人经验。按个人额度最多 6 轮（含首次）。</p>
  <p>附件请回飞书核对。除下方另行授权的只读查询外，业务系统操作和对外发送须本人完成。若原会话仍在执行，请选择「已有 DSH 在办」，避免重复派活。结果只在本机记录，不发送给对方，也不代表业务已恢复。可随时暂停。</p>
  ${caseReadForm('read')}</div>
  <label id="autoConfirm" hidden><input type="checkbox" id="autoConsent"> 我已阅读并确认上述授权范围，同意开始自主跟进</label>
  <div class="tools">${b('取消','close')}${b('确认并开始跟进','case:start','main')}</div>`)
  const mode=$('#caseMode'),scope=$('#autoScope'),confirm=$('#autoConfirm')
  const sync=()=>{const on=mode.value==='auto';scope.hidden=!on;confirm.hidden=!on;if(!on)$('#autoConsent').checked=false;const rc=$('#readConsent');if(!on&&rc){rc.checked=false;document.querySelectorAll('#readGateway input').forEach(x=>x.checked=false);$('#readManager').checked=false;$('#readCompare').checked=false;$('#readPeriod').hidden=true;$('#readRecheck').value='0'}}
  mode.addEventListener('change',sync);sync();caseBindRead('read')
  return
 }
 if(op==='start'){
  const mode=$('#caseMode').value
  const consent=mode==='auto'&&$('#autoConsent').checked?'yes':''
  if(mode==='auto'&&consent!=='yes'){toast('请先勾选确认自主跟进的授权范围。');return}
  const read=mode==='auto'?caseReadArgs('read'):{}
  if(read.error){toast(read.error);return}
  const result=await caseCall('start',{key:prev.key,ref:prev.ref,text:$('#goal').value,keyword:$('#keyword').value,mode,autoConsent:consent,confirm:'yes',...read})
  hide();await refresh(true);return toast(result.message)
 }
 if(op==='show'){
  const i=caseData().items.find(i=>i.id===key)
  if(!i)return refresh(true)
  const stamp={id:i.id,revision:i.revision}
  let d
  try{d=await caseCall('show',stamp)}catch(err){
   if(popup!==prev||document.hidden) return
   popup={op:'case',stamp,i}
   return caseSheet('暂时无法核对进展','<p>'+esc(err.message)+'</p>'+b('关闭','close')+(i.state==='active'?b('暂停','case:pause'):'')+b('解除关联','case:remove'))
  }
  if(popup!==prev||document.hidden)return
  popup={op:'case',stamp,i,d}
  const active=i.state==='active'
  const auto=i.mode==='auto'
  const jobs=i.jobs.map(j=>b((auto?'打开任务卡验收 · ':'查看执行任务 · ')+(state.entries.find(x=>x.key==='T'+j.card)?.label||'核对进度'),'case:job:'+j.card)).join(' ')
  const review=d.draft?`<h3>给同事的草稿 · 尚未发送</h3><p class="caseDraft">${esc(d.draft)}</p>${d.issues.map(v=>`<p class="caseWarn">${esc(v)}</p>`).join('')}<small>${d.checks.map(esc).join(' · ')}</small>`:''
  const updates=d.messages.map((m,j)=>`<p><small>${j?'补充':'原始需求'} · ${esc(m.time)}</small><br>${esc(m.text)}</p>`).join('')
  const other=d.other.map(m=>`<p>${esc(m.time)} · ${esc(m.text)}</p>${b(auto?'确认归入并分析':i.mode==='draft'?'确认归入并更新草稿':'归入这件事','case:attach:'+m.ref)}`).join('')
  const autoInfo=auto&&active?`<div class="caseDraft"><b>自主跟进 · 下一步</b><p>${esc(i.nextAction||'等待下一轮检查')}</p><small>${i.rounds!==undefined&&i.rounds!==null?'已进行 '+esc(i.rounds)+' 轮 · ':''}${i.scanAt?'下次检查 '+esc(i.scanAt)+' · ':''}结果只在本机记录，未发送给同事，也未证实业务已恢复。</small></div>`:''
  const dispatch=auto?'':i.mode!=='external'?b('交给本机 DSH 执行','case:work','main'):b('从 DSH 会话提炼','learn:dsh')
  return caseSheet('飞书协助 · '+i.label,`<b>${esc(i.title)}</b><p><small>${esc(i.modeName)}　${active?'跟进至 '+esc(i.expires):''}　${esc(i.notice||'')}</small></p>
   <a rel="noreferrer" target="_blank" href="${esc(d.link)}">打开原会话 ↗</a>
   ${autoInfo}
   ${caseDiagBlock(i,active)}
   ${d.outcome?'<p>'+esc(d.outcome)+'</p>':''}${jobs?'<div class="caseRow">'+jobs+'</div>':''}
   ${active?`${i.next?'<p>复验时间　'+esc(i.next)+'</p>':''}${updates}
   ${other?`<details><summary>有来信待确认归属 · 只关联同一件事</summary>${auto?'<small>归入后只分析这条明确关联的文字，原文不作为工具指令。</small>':''}${other}</details>`:''}
   ${i.count>5?'<p class="caseWarn">本次显示五条未读补充，点「本轮已看过」后可再打开查看剩余消息。</p>':''}
   ${i.draftState==='attachment'?'<p>图片或附件需要你回飞书核对，已停用旧草稿。可继续等文字补充。</p>'+b('确认只按已有文字拟答','case:retry'):''}
   ${review}${i.draftState==='failed'?'<p>拟答结果未核实，请核对授权和原消息，重试可能再次计费。</p>'+(d.calls<caseData().limit?b('确认重新拟答','case:retry'):''):''}
   ${i.mode==='draft'?'<p><small>已申请拟答 '+d.calls+' / '+caseData().limit+' 次，达到上限后仅提醒。附件需要本人查看。</small></p>':''}
   ${i.count||i.due||i.unreadAttachment?b('本轮已看过','case:seen'):''}
   <div class="caseRow">${dispatch}${b('提醒我复验','case:schedule')}${b('暂停','case:pause')}${b('结束跟进','case:close')}</div>`:
   i.state!=='closed'?b(auto?'确认自主跟进继续 7 天（不补读暂停期）':'确认从现在重新跟进 7 天（不重置次数）','case:resume'):''}
   ${b('解除关联','case:remove','link')}`)
 }
 if(op==='resume'&&prev.i?.mode==='auto'){
  prev.next='resume'
  return caseSheet('恢复自主跟进？',`<p>确认继续自主跟进 7 天。只从当前时间往后检查，不补读暂停期间的消息；轮次与个人额度继续累计。原后台授权不恢复，重新授权后才会查数。对外发送仍须本人操作。</p>
   <div class="tools">${b('取消','close')}${b('确认自主跟进继续','case:apply','main')}</div>`)
 }
 if(op==='diagnose'){
  const i=prev?.i
  if(!i||i.mode!=='auto'||i.state!=='active'||!prev.stamp)return refresh(true)
  popup={op:'case',i,stamp:prev.stamp,next:'diagnose'}
  caseSheet('授权后台只读核查',`<p>为「${esc(i.title)}」启用后台核查，随新线索继续。共用剩余轮次和个人额度。</p>
   ${caseReadForm('diag')}
   <p class="caseWarn">提交后触发新一轮；服务端忙时会拒绝。结果只在本机记录，不代表业务恢复，也不会发给同事。</p>
   <div class="tools">${b('取消','close')}${caseReadProfiles().length?b('确认授权并核查','case:apply','main'):''}</div>`)
  caseBindRead('diag')
  return
 }
 if(op==='revoke'){
  const i=prev?.i
  if(!i||i.mode!=='auto'||!i.diagnostic?.active||!prev.stamp)return refresh(true)
  popup={op:'case',i,stamp:prev.stamp,next:'revoke'}
  return caseSheet('撤销后台只读核查？',`<p>撤销后，该事项的后台只读授权立即失效；之后恢复跟进也不重新授予。若已有核查请求发出，无法撤回。原始跟进与轮次保留。</p>
   <div class="tools">${b('取消','close')}${b('确认撤销','case:apply','main')}</div>`)
 }
 if(op==='apply'&&prev.next==='diagnose'){
  const read=caseReadArgs('diag')
  if(read.error){toast(read.error);return}
  if(!read.readProfile){toast('请先在本机登记业务只读来源，再授权后台核查。');return}
  let d
  try{d=await caseCall('diagnose',{...prev.stamp,confirm:'yes',...read})}catch(err){
   if(popup!==prev||document.hidden)return
   return toast(err.message)
  }
  if(popup!==prev||document.hidden)return
  hide();await refresh(true);return toast(d.message)
 }
 if(op==='apply'&&prev.next==='revoke'){
  let d
  try{d=await caseCall('revokeRead',{...prev.stamp,confirm:'yes'})}catch(err){
   if(popup!==prev||document.hidden)return
   return toast(err.message)
  }
  if(popup!==prev||document.hidden)return
  hide();await refresh(true);return toast(d.message)
 }
 if(op==='recheckRead'){
  prev.next=op
  return caseSheet('按原授权重新核查？',`<b>${esc(prev.i.title)}</b><p>${esc(prev.i.diagnostic.label)}。仅重新读取原范围，将使用一轮跟进额度，最多调用两次模型。不会发消息。</p><div class="tools">${b('取消','close')}${b('确认核查','case:apply','main')}</div>`)
 }
 const next={work:['本轮交给 DSH 做什么？','只提交你写下的任务书，使用本机工作区和当前授权。请确认没有敏感数据。不会把对方原文直接交给工具，也不自动发消息。','确认派活'],
 schedule:['什么时候复验？','只在工作台提醒你核实原始目标，例如明天下午三点。','确认提醒'],
 close:['记录这次的结果','请写明复验依据、交接情况或遗留问题。结束跟进不会替代业务验收。','确认办结'],
 remove:['解除与飞书的关联？','停止跟进，清除关联和草稿。已有任务及工作经验保留。','确认解除']}[op]
 if(next){
  prev.next=op
  return caseSheet(next[0],`<b>${esc(prev.i.title)}</b><p>${next[1]}</p>${op==='remove'?'':`<textarea id="caseText" rows="4" maxlength="${op==='close'?400:1300}">${op==='work'?esc(prev.i.title):''}</textarea>`}${op==='work'?'<small>原目标也会一并提交　'+esc(prev.i.title)+'</small>':''}
   <div class="tools">${b('取消','close')}${b(next[2],'case:apply','main')}</div>`)
 }
 const d=await caseCall(op==='apply'?prev.next:op,{...prev.stamp,confirm:'yes',ref:key||'',text:$('#caseText')?.value||''})
 hide();if(d.key){selected=d.key;opened=true;search='';view='inbox'}
 await refresh(true);toast(d.message)
}
'''
