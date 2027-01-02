"""Owner-only status and actions, bundled with the workbench."""
CSS = r"""
.growth{padding:22px 24px}.growth .numbers{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}
.growth .numbers button{font:inherit;color:inherit;background:#f4f7fb;border-radius:12px;padding:16px;text-align:left;border:1px solid transparent}
.growth .numbers button:hover,.growth .numbers button[aria-pressed=true]{border-color:#655dcc;background:#f4f3ff}
.growth .numbers b{font-size:26px;display:block;margin-top:4px;font-variant-numeric:tabular-nums}
.growth .row,.methods .heading,.methods .tools,.methods .method .row{flex-wrap:wrap;gap:10px}
.growth p{line-height:1.65;margin:8px 0}.growth details{margin-top:15px;padding-top:15px;border-top:1px solid var(--line)}
.growth summary{cursor:pointer;font-weight:600}.growth small{color:#576280}
@media(max-width:650px){.growth .numbers{grid-template-columns:1fr 1fr}.growth{padding:14px}.growth .numbers button{padding:10px}}
"""
JS = r"""
let methodFilter='all'
function growthPanel(){
 const g=state.growth
 const stats=[['本人待确认',g.drafts,'draft'],['已确认方法',g.active,'active'],['待复核',g.revisit,'revisit'],['KM 已同步',g.cached,'km']]
 const cells=stats.map(([title,count,action])=>`<button data-do="learn:${action}" aria-pressed="${action===methodFilter}">${title}<b>${count}</b></button>`).join('')
 const last=g.lastState==='ok'?`扫描 ${g.scanned} 条，符合条件 ${g.eligible} 条，生成 ${g.produced} 条候选。${esc(g.skipped)}`:
   g.lastState==='error'?'上次运行失败，检查模型与连接后再试。':'尚无本轮明细，可检查近 14 天的输入。'
 return `<section class="pane growth"><div class="numbers">${cells}</div>
 <p>业务调查 · 取证方法 ${g.paths||0} 条 · 受阻复查 ${g.gaps||0} 条（含待确认）</p>
 <small>记录哪些来源有用、哪些缺口需要复查。确认后仅供本人参考，负反馈会暂停引用。</small>
 <div class="row"><strong>本人问答提炼 · ${g.mining?'已开启':'当前不可用'}</strong><small>${g.last?'最近调度 '+esc(g.last):'暂无调度记录'}</small></div>
 <p>${last}</p>
 <small>${g.mining?'仅限本人'+(g.group?'的提问':'私聊')+'，评分达到 '+g.score+' 自动提交个人 KM 待确认。'+(g.next?'下次最早 '+esc(g.next):''):'请检查设置与连接中的本人问答授权、KM 和公司模型。'}</small>
 <div class="tools">${g.mining?b('检查近 14 天','learn:inspect')+b('立即提炼新问答','learn:mine'):b('检查授权与连接','view:settings')}${b('从 DSH 会话提炼','learn:dsh')}</div>
 <details><summary>复用与上传 · 提供参考 ${g.refs} 次 · 待传 ${g.waiting===null?"数量未知":(g.waiting+g.pending)+" 条"}${g.uploadError?' · 有上传异常':''}</summary>
 <p>工作方法收到 ${g.votes} 次反馈，其中有用 ${g.positive} 次。提供给模型不代表实际采用。</p>
 <p>工作方法投稿 · KM 已接收 ${g.submitted} 条，未接收 ${g.rejected} 条，待传 ${g.pending} 条。问答候选待传 ${g.waiting===null?'未知':g.waiting+' 条'}。${g.checkDevice?'有未能核对归属的旧队列。已隔离，请本人核对原设备和连接。':g.uploadError?'请检查连接与本机队列，原记录已保留。':''}</p>
 <small>这些是本机记录。个人 KM 的待确认总数和审核结果请在知识控制台核对。</small></details></section>`
}
function filteredMethods(){
 const rank=t=>t.reason||t.state==='draft'?'draft':t.state==='active'&&t.revisit?'revisit':t.state
 const order=['revisit','draft','active','retired']
 return [...state.tips,...state.methods].filter(t=>methodFilter==='all'||rank(t)===methodFilter)
   .sort((a,b)=>order.indexOf(rank(a))-order.indexOf(rank(b)))
}
async function learn(op){
 if(op==='km'){view='km';page=1;tier='all';return refresh(true)}
 if(['all','draft','active','revisit'].includes(op)){
   methodFilter=op===methodFilter?'all':op;render();return
 }
 if(op==='inspect'){
   const d=await api('learning',{op})
   popup={op:'learning'}
   return caseSheet('近 14 天 · 只读检查',`<p>已处理问答 ${d.scanned} 条，符合提炼条件 ${d.eligible} 条。</p><p>${esc(d.skipped||'没有被过滤的记录。')}</p><small>含已经处理过的历史记录。本次不调用模型、不提交、不改变提炼进度。</small><p>${b('知道了','close','main')}</p>`)
 }
 if(op==='mine'||op==='dsh'){
   const dsh=op==='dsh'
   popup={op:'learning',mode:op}
   return caseSheet(dsh?'从一个 DSH 会话提炼':'立即提炼新增问答？',dsh?
    `<p>仅这一次读取你有权使用的本机 DSH 会话。只分析已完成轮次的最终答复，按识别到的场景生成通用检查步骤。不会复制原话、调用模型、提交 KM 或接管会话。</p>
    <label>DSH 会话编号<input id="learnSession" autocomplete="off" maxlength="44" placeholder="session-…"></label>
    ${b('取消','close')}${b('授权本次读取并生成草稿','learn:apply','main')}`:
    `<p>只处理还没提炼过的本人问答。经筛选后最多 ${state.growth.limit} 条会交给公司模型，可能消耗个人额度。符合条件的候选自动进入个人 KM 待确认。不会自动共享。</p>
    ${b('取消','close')}${b('确认提炼','learn:apply','main')}`)
 }
 if(op==='apply'&&popup?.op==='learning'){
   const d=await api('learning',{op:popup.mode,session:$('#learnSession')?.value||'',confirm:'本人确认'})
   hide();view='methods';methodFilter='all';await refresh(true);toast(d.message)
 }
}
"""
