"""Local-only case controls. No external send action or persisted browser data."""
CSS = r'''
.cases{margin:0 0 18px;padding:16px 20px}.caseRow{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:10px 0}
.caseRow>button:first-child{max-width:100%;white-space:normal;overflow-wrap:anywhere;text-align:left}
.caseList{max-height:42vh;overflow:auto}.caseBox{line-height:1.65;overflow-wrap:anywhere}
.caseBox h3{margin:18px 0 5px;font-size:15px}.caseBox p{margin:7px 0;white-space:pre-wrap}
.caseBox :is(input:not([type=radio]),textarea,select){width:100%;display:block;border:1px solid #cfd6e4;padding:10px;border-radius:9px;margin:6px 0 12px;box-sizing:border-box;font:inherit;color:inherit;background:white}
.caseBox :is(input[type=radio]){width:auto;margin-right:6px}.caseBox label{display:block;margin:10px 0}
.caseBox .pick{display:block;background:#f3f6fc;color:#273450;border:1px solid transparent;padding:12px;width:100%;white-space:normal;text-align:left;line-height:1.55;overflow-wrap:anywhere;margin:6px 0}
.caseBox .pick:hover{border-color:#5650d3}.caseBox small,.cases small{color:#536585}.caseBox a{color:#4846c0}.caseBox details{border-top:1px solid #dddfea;padding:10px 0}
.caseWarn{padding:10px;background:#fff5e5;color:#8b4906;border-radius:8px}.caseDraft{padding:13px;background:#f0f6ff;border-radius:10px}
@media(max-width:700px){.cases{padding:12px}.caseRow{gap:6px}.caseBox .tools{flex-wrap:wrap}}
'''
JS = r'''
const caseCall=(op,args={})=>api('case',{op,...args})
const caseData=()=>state.cases||{items:[],intent:''}
function casePanel(){
 const {intent,items}=caseData()
 if(!intent&&!items.length)return ''
 const row=i=>`<div class="caseRow">${b(i.title,'case:show:'+i.id,'link')}<span class="badge s${i.count||i.due||i.notice?0:1}">${esc(i.label)}</span>
 <small>${esc(i.modeName)} · ${esc(i.notice|| (i.last?'上次检查 '+i.last:'等待首次检查'))}${i.jobs.length?' · 关联任务 '+i.jobs.length:''}</small></div>`
 const recent=items.filter(i=>i.state==='active'),past=items.filter(i=>i.state!=='active')
 return `<section class="pane cases"><b>飞书协助</b>　<small>只在本机跟进，不自动给同事发消息</small>
 ${intent?`<p>${esc(intent)}</p>${b('选择同事与原消息','case:new','main')}${b('忽略','case:dismiss','link')}`:''}
 ${recent.map(row).join('')}${past.length?`<details><summary>已暂停、到期或办结 · ${past.length}</summary>${past.map(row).join('')}</details>`:''}</section>`
}
function caseSheet(title,html){
 sheet(title,'<div class="caseBox">'+html+'</div>')
}
function startCase(original=''){
 const words=original||caseData().intent
 const target=words.match(/(?:盯着|留意|关注|跟进|盯一下)([^，。！、]{1,15})的(?:消息|回复|来信)/)?.[1]||''
 popup={op:'case',words}
 caseSheet('跟进一件飞书上的事',`<p>先选同事，再选原始需求。确认后，工作台会单独跟进这件事。</p>
 <label>想让助手帮你做什么？<textarea id="caseWords" rows="3" maxlength="320" placeholder="例如，帮我跟进广告事件异常，明早复核购买归因。">${esc(words)}</textarea></label>
 <label>同事姓名或飞书会话链接<input id="caseName" value="${esc(target)}" placeholder="留空可选内部私聊"></label>
 ${b('查找同事','case:people','main')} <small>只读取内部会话目录，选中后才看该私聊近 3 天消息。</small><div id="people"></div>`)
}
async function caseRun(op,key){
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
  return caseSheet('确认跟进范围',`<b>${esc(prev.d.name)} · ${esc(m.time)}</b><p class="caseDraft">${esc(m.text)}</p>
  <label>这次要解决什么？<textarea id="goal" rows="2" maxlength="320">${esc(prev.words)}</textarea></label>
  <label>关联词（可选）<input id="keyword" maxlength="32" placeholder="例如 CA 购买归因"></label>
  <small>只自动关联明确引用或唯一命中关联词的来信。其他消息由你选择，图片附件回飞书查看。</small>
  <label>跟进方式<select id="caseMode"><option value="watch">仅提醒我 · 不使用模型</option><option value="external">已有 DSH 在办 · 只看更新，不重复派活</option><option value="draft">自动拟答 · 使用本人模型额度</option></select></label>
  <small>未来 7 天定期检查该私聊。自动拟答会把目标、原始需求和最近 5 条关联来信文字片段交给公司模型，每件事最多 ${caseData().limit} 次，只在本机留草稿。其他方式不传正文。可随时暂停。</small>
  <div class="tools">${b('取消','close')}${b('确认并开始跟进','case:start','main')}</div>`)
 }
 if(op==='start'){
  const result=await caseCall('start',{key:prev.key,ref:prev.ref,text:$('#goal').value,keyword:$('#keyword').value,mode:$('#caseMode').value,confirm:'yes'})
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
  const jobs=i.jobs.map(j=>b('查看执行任务 · '+(state.entries.find(x=>x.key==='T'+j.card)?.label||'核对进度'),'case:job:'+j.card)).join(' ')
  const review=d.draft?`<h3>给同事的草稿 · 尚未发送</h3><p class="caseDraft">${esc(d.draft)}</p>${d.issues.map(v=>`<p class="caseWarn">${esc(v)}</p>`).join('')}<small>${d.checks.map(esc).join(' · ')}</small>`:''
  const updates=d.messages.map((m,j)=>`<p><small>${j?'补充':'原始需求'} · ${esc(m.time)}</small><br>${esc(m.text)}</p>`).join('')
  const other=d.other.map(m=>`<p>${esc(m.time)} · ${esc(m.text)}</p>${b(i.mode==='draft'?'确认归入并更新草稿':'归入这件事','case:attach:'+m.ref)}`).join('')
  return caseSheet('飞书协助 · '+i.label,`<b>${esc(i.title)}</b><p><small>${esc(i.modeName)}　${active?'跟进至 '+esc(i.expires):''}　${esc(i.notice||'')}</small></p>
   <a rel="noreferrer" target="_blank" href="${esc(d.link)}">打开原会话 ↗</a>
   ${d.outcome?'<p>'+esc(d.outcome)+'</p>':''}${jobs?'<div class="caseRow">'+jobs+'</div>':''}
   ${active?`${i.next?'<p>复验时间　'+esc(i.next)+'</p>':''}${updates}
   ${other?'<details><summary>有来信待确认归属 · 只关联同一件事</summary>'+other+'</details>':''}
   ${i.count>5?'<p class="caseWarn">本次显示五条未读补充，点「本轮已看过」后可再打开查看剩余消息。</p>':''}
   ${i.draftState==='attachment'?'<p>图片或附件需要你回飞书核对，已停用旧草稿。可继续等文字补充。</p>'+b('确认只按已有文字拟答','case:retry'):''}
   ${review}${i.draftState==='failed'?'<p>拟答结果未核实，请核对授权和原消息，重试可能再次计费。</p>'+(d.calls<caseData().limit?b('确认重新拟答','case:retry'):''):''}
   ${i.mode==='draft'?'<p><small>已申请拟答 '+d.calls+' / '+caseData().limit+' 次，达到上限后仅提醒。附件需要本人查看。</small></p>':''}
   ${i.count||i.due?b('本轮已看过','case:seen'):''}
   <div class="caseRow">${i.mode!=='external'?b('交给本机 DSH 执行','case:work','main'):b('从 DSH 会话提炼','learn:dsh')}${b('安排复验','case:schedule')}${b('暂停','case:pause')}${b('结束跟进','case:close')}</div>`:
   i.state!=='closed'?b('确认从现在重新跟进 7 天（不重置次数）','case:resume'):''}
   ${b('解除关联','case:remove','link')}`)
 }
 const next={work:['本轮交给 DSH 做什么？','只提交你写下的任务书，使用本机工作区和当前授权。请确认没有敏感数据。不会把对方原文直接交给工具，也不自动发消息。','确认派活'],
 schedule:['什么时候复验？','只在工作台提醒你核实原始目标，例如明天下午三点。','确认提醒'],
 close:['记录这次的结果','请写明复验依据、交接情况或遗留问题。结束跟进不会替代业务验收。','确认办结'],
 remove:['解除与飞书的关联？','停止跟进，清除关联和草稿。已有任务及工作经验保留。','确认解除']}[op]
 if(next){
  prev.next=op
  return caseSheet(next[0],`<p>${next[1]}</p>${op==='remove'?'':`<textarea id="caseText" rows="4" maxlength="${op==='close'?400:1300}">${op==='work'?esc(prev.i.title):''}</textarea>`}${op==='work'?'<small>原目标也会一并提交　'+esc(prev.i.title)+'</small>':''}
   <div class="tools">${b('取消','close')}${b(next[2],'case:apply','main')}</div>`)
 }
 const d=await caseCall(op==='apply'?prev.next:op,{...prev.stamp,confirm:'yes',ref:key||'',text:$('#caseText')?.value||''})
 hide();if(d.key){selected=d.key;opened=true;search='';view='inbox'}
 await refresh(true);toast(d.message)
}
'''
