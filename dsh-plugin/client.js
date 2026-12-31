/**
 * 飞书 Bridge 任务收件箱 —— Client 半
 *
 * 数据全部来自 Host 半的同源路由（不发任何跨域请求）：
 *   GET  feishu-bridge/status            任务列表 + 面板保留状态 + 健康信息
 *   POST feishu-bridge/decision          精简面板：批准派发 / 不批准 / 接手
 *   POST feishu-bridge/start             领取并开工（注入会话、切工作目录）
 *   POST feishu-bridge/release           退回给机器（交还 headless）
 *   POST feishu-bridge/draft             读会话里最后一条回复当草稿
 *   POST feishu-bridge/report            回填飞书 → 收尾账本 → 释放事件
 *
 * 安全原则：加载 / 渲染 / slot 注册全部 try-catch；任何失败最多让这一块不出现，
 * 不影响页面与 DSH 其它功能。失败语义一律显示出来（不装作成功）。
 */
window.__ModuleLoader__.load({
  id: '@local/dsh-feishu-bridge',
  factory(require) {
    let React
    try {
      React = require('react')
    } catch (error) {
      return { apply() {} }
    }

    const h = React.createElement
    const POLL_MS = 5000
    const MAX_ROWS = 5

    const styles = {
      wrap: {
        display: 'flex',
        flexDirection: 'column',
        gap: '6px',
        margin: '2px 0',
        width: '100%',
      },
      pill: {
        display: 'inline-flex',
        alignSelf: 'flex-start',
        alignItems: 'center',
        gap: '8px',
        padding: '3px 10px',
        borderRadius: '999px',
        border: '1px solid var(--dsw-alias-border-l1, rgba(127,127,127,0.25))',
        background: 'var(--dsw-alias-bg-layer-2, rgba(127,127,127,0.08))',
        fontSize: '12px',
        lineHeight: '18px',
        color: 'var(--dsw-alias-label-secondary, #6b7280)',
        userSelect: 'none',
      },
      card: {
        border: '1px solid var(--dsw-alias-border-l1, rgba(127,127,127,0.25))',
        background: 'var(--dsw-alias-bg-layer-1, rgba(127,127,127,0.05))',
        borderRadius: '10px',
        padding: '8px 10px',
        display: 'flex',
        flexDirection: 'column',
        gap: '6px',
      },
      header: {
        display: 'flex',
        alignItems: 'center',
        gap: '8px',
        fontSize: '12px',
        color: 'var(--dsw-alias-label-secondary, #6b7280)',
      },
      row: {
        display: 'flex',
        flexDirection: 'column',
        gap: '4px',
        paddingTop: '6px',
        borderTop: '1px solid var(--dsw-alias-border-l1, rgba(127,127,127,0.18))',
      },
      sections: {
        display: 'flex',
        flexDirection: 'column',
        gap: '8px',
      },
      section: {
        display: 'flex',
        flexDirection: 'column',
        gap: '6px',
      },
      sectionHead: {
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        gap: '8px',
      },
      sectionTitle: {
        fontSize: '12px',
        lineHeight: '18px',
        fontWeight: 600,
        color: 'var(--dsw-alias-label-primary, #111827)',
      },
      firstRow: {
        display: 'flex',
        flexDirection: 'column',
        gap: '4px',
      },
      title: {
        fontSize: '13px',
        lineHeight: '20px',
        color: 'var(--dsw-alias-label-primary, #111827)',
        fontWeight: 500,
        wordBreak: 'break-word',
      },
      meta: {
        display: 'flex',
        flexWrap: 'wrap',
        alignItems: 'center',
        gap: '8px',
        fontSize: '12px',
        lineHeight: '18px',
        color: 'var(--dsw-alias-label-secondary, #6b7280)',
      },
      badge: {
        padding: '0 6px',
        borderRadius: '6px',
        background: 'var(--dsw-alias-bg-layer-2, rgba(127,127,127,0.10))',
        color: 'var(--dsw-alias-label-secondary, #6b7280)',
        fontSize: '11px',
        lineHeight: '18px',
      },
      badgeWarn: {
        color: 'var(--dsw-alias-state-warn-primary, #d97706)',
      },
      badgeError: {
        color: 'var(--dsw-alias-state-error-primary, #b91c1c)',
      },
      actions: {
        display: 'flex',
        alignItems: 'center',
        gap: '8px',
        flexWrap: 'wrap',
      },
      button: {
        border: '1px solid var(--dsw-alias-border-l2, rgba(127,127,127,0.35))',
        background: 'transparent',
        color: 'var(--dsw-alias-label-primary, #111827)',
        borderRadius: '7px',
        padding: '2px 10px',
        fontSize: '12px',
        lineHeight: '20px',
        cursor: 'pointer',
      },
      buttonDanger: {
        color: 'var(--dsw-alias-state-error-primary, #b91c1c)',
        borderColor: 'var(--dsw-alias-state-error-primary, #b91c1c)',
      },
      buttonPrimary: {
        background: 'var(--dsw-alias-brand-primary, #1f6feb)',
        borderColor: 'var(--dsw-alias-brand-primary, #1f6feb)',
        color: '#ffffff',
      },
      note: {
        fontSize: '12px',
        lineHeight: '18px',
        color: 'var(--dsw-alias-label-secondary, #6b7280)',
      },
      noteError: {
        fontSize: '12px',
        lineHeight: '18px',
        color: 'var(--dsw-alias-state-error-primary, #b91c1c)',
      },
      noteWarn: {
        fontSize: '12px',
        lineHeight: '18px',
        color: 'var(--dsw-alias-state-warn-primary, #d97706)',
      },
      editor: {
        display: 'flex',
        flexDirection: 'column',
        gap: '6px',
      },
      textarea: {
        width: '100%',
        minHeight: '72px',
        boxSizing: 'border-box',
        resize: 'vertical',
        padding: '6px 8px',
        borderRadius: '8px',
        border: '1px solid var(--dsw-alias-border-l1, rgba(127,127,127,0.25))',
        background: 'var(--dsw-alias-bg-base, transparent)',
        color: 'var(--dsw-alias-label-primary, #111827)',
        fontSize: '12px',
        lineHeight: '18px',
        fontFamily: 'inherit',
      },
      dot: {
        width: '6px',
        height: '6px',
        borderRadius: '50%',
        flex: '0 0 auto',
        background: 'var(--dsw-alias-state-idle-primary, #9ca3af)',
      },
      dotActive: {
        background: 'var(--dsw-alias-brand-primary, #1f6feb)',
      },
      dotWarn: {
        background: 'var(--dsw-alias-state-warn-primary, #d97706)',
      },
    }

    function dotStyle(kind) {
      if (kind === 'active') return { ...styles.dot, ...styles.dotActive }
      if (kind === 'warn') return { ...styles.dot, ...styles.dotWarn }
      return styles.dot
    }

    function bridgeReason(reason) {
      switch (reason) {
        case 'workspace-unavailable': return '请检查工作台连接、接收权限和本人身份'
        case 'db-missing': return 'bridge 状态库不存在'
        case 'schema-mismatch': return 'bridge 版本未适配'
        case 'sqlite-unavailable': return '当前 Node 不支持只读 sqlite'
        case 'schema-unreadable': return 'bridge 版本号读不出'
        case 'read-failed': return '读取 bridge 账本失败'
        case 'cli-fallback-failed': return '读取 bridge 账本失败（CLI 兜底也没成）'
        default: return 'bridge 未连接'
      }
    }

    function sourceLabel(source) {
      if (source === 'owner_direct') return '你直接下令'
      if (source === 'card') return '你批的卡'
      return source || '来源未知'
    }

    function chatLabel(chatId) {
      if (!chatId) return '会话未知'
      return (chatId.startsWith('oc_') ? '会话 ' : '') + chatId.slice(0, 10)
    }

    /** 待人工项的时间：只到分钟，面板上一行放得下。 */
    function stamp(ms) {
      const value = Number(ms)
      if (!Number.isFinite(value) || value <= 0) return ''
      try {
        const date = new Date(value)
        const pad = number => String(number).padStart(2, '0')
        return pad(date.getMonth() + 1) + '-' + pad(date.getDate())
          + ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes())
      } catch {
        return ''
      }
    }

    /**
     * 「没回上」的一行：消息/出站/待办三类，只读展示。
     *
     * 为什么不做按钮：这批事件属于回话端（replier），panel 角色领不到，也不该在这里补回复；
     * 要处理就去 `feishu-bridge attention list` / 让回话端重试。给一个假按钮只会骗人点。
     */
    function AttentionRow(props) {
      const row = props.row
      const where = row.chatName || chatLabel(row.chatId)
      const when = stamp(row.whenMs)
      const also = Array.isArray(row.also) ? row.also : []
      return h('div', { style: props.first ? styles.firstRow : styles.row },
        h('div', { style: styles.title }, String(row.kind || '待人工') + ' · ' + String(where || '—')),
        h('div', { style: styles.meta },
          h('span', { style: { ...styles.badge, ...styles.badgeWarn } }, String(row.state || '待人工')),
          row.ref ? h('span', null, String(row.ref)) : null,
          when ? h('span', null, when) : null,
          row.attempts > 0 ? h('span', null, '挂了 ' + String(row.attempts) + ' 次') : null),
        // 同一次失败在账本里还有派生记录（dead 的 message 事件、派生的 attention 待办）：
        // 折成一行说明，ref 一个不丢——人还要拿它去 `attention close`。
        also.length
          ? h('div', { style: styles.meta },
            h('span', { style: styles.note },
              '另有 ' + String(also.length) + ' 条：'
              + also.map(item => String(item.ref) + ' ' + String(item.state)).join('、')))
          : null,
        row.reason ? h('div', { style: styles.meta },
          h('span', { style: styles.noteWarn }, String(row.reason).slice(0, 120))) : null,
        row.preview ? h('div', { style: styles.meta },
          h('span', null, String(row.preview))) : null)
    }

    function countdown(ms) {
      if (!Number.isFinite(ms) || ms <= 0) return '00:00'
      const total = Math.floor(ms / 1000)
      const mm = String(Math.floor(total / 60)).padStart(2, '0')
      const ss = String(total % 60).padStart(2, '0')
      return mm + ':' + ss
    }

    async function postJson(path, body) {
      const response = await fetch(new URL(path, document.baseURI).toString(), {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body || {}),
      })
      let payload = null
      try { payload = await response.json() } catch (error) { payload = null }
      if (!response.ok) {
        throw new Error((payload && payload.error) || ('HTTP ' + String(response.status)))
      }
      return payload
    }

    function errorText(value, fallback) {
      if (!value) return fallback
      return value instanceof Error ? value.message : String(value)
    }

    /** "等了 3 分钟"：卡等的是人，所以以分钟为主；超过 1 小时才说小时。 */
    function waitedLabel(seconds) {
      if (!Number.isFinite(seconds) || seconds < 0) return ''
      if (seconds < 60) return '刚提出来'
      const minutes = Math.floor(seconds / 60)
      if (minutes < 60) return '等了 ' + String(minutes) + ' 分钟'
      return '等了 ' + String(Math.floor(minutes / 60)) + ' 小时'
    }

    /**
     * 待批卡：**「看」和「点」都在面板里**（以前只有飞书私聊能批，面板永远停在"没任务"）。
     *
     * 点完不等结果：`/feishu-bridge/approve` 写的是账本，批完 bridge 会在同一个事务里派
     * work 事件，面板下一拍（≤1.5s）就会把它领成"在办卡"——这里只负责把失败原因说清楚。
     */
    function ApprovalRow(props) {
      const card = props.card
      const [busy, setBusy] = React.useState(null)
      const [error, setError] = React.useState(null)
      const [note, setNote] = React.useState(null)

      const decide = async decision => {
        if (busy) return
        setBusy(decision)
        setError(null)
        setNote(null)
        try {
          const result = await postJson('feishu-bridge/approve', { taskId: card.taskId, decision })
          if (result && result.ok === false) {
            setError((decision === 'approve' ? '批准没成：' : '退回没成：')
              + String(result.message || result.error || '未知原因'))
          } else {
            setNote(decision === 'approve' ? '已批准，正在派活…' : '已回绝')
          }
          await props.onRefresh()
        } catch (err) {
          setError((decision === 'approve' ? '批准失败：' : '退回失败：') + errorText(err, '未知错误'))
        } finally {
          setBusy(null)
        }
      }

      return h('div', { style: props.first ? styles.firstRow : styles.row },
        h('div', { style: styles.title }, card.title),
        h('div', { style: styles.meta },
          card.cardNo ? h('span', { style: styles.badge }, '#' + String(card.cardNo)) : null,
          h('span', { style: styles.badge }, '待批'),
          h('span', null, chatLabel(card.chatId)),
          card.waitingSeconds !== null ? h('span', null, waitedLabel(card.waitingSeconds)) : null),
        h('div', { style: styles.actions },
          h('button', {
            type: 'button',
            style: { ...styles.button, ...styles.buttonPrimary, ...(busy ? { opacity: 0.6 } : {}) },
            disabled: Boolean(busy),
            onClick: () => decide('approve'),
          }, busy === 'approve' ? '批准中…' : '批准'),
          h('button', {
            type: 'button',
            style: { ...styles.button, ...styles.buttonDanger, ...(busy ? { opacity: 0.6 } : {}) },
            disabled: Boolean(busy),
            onClick: () => decide('reject'),
          }, busy === 'reject' ? '退回中…' : '不做'),
          h('span', { style: styles.note }, '批了就派给干活端（面板在线时先归面板）')),
        error ? h('div', { style: styles.noteError }, error) : null,
        note ? h('div', { style: styles.note }, note) : null)
    }

    function TaskRow(props) {
      const task = props.task
      const sessionId = props.sessionId
      // 默认 false：不在当前会话里开工（零污染），批准后由干活端在独立目录执行。
      const sessionWork = props.sessionWork === true
      const [busy, setBusy] = React.useState(null)
      const [error, setError] = React.useState(null)
      const [editorOpen, setEditorOpen] = React.useState(false)
      const [draftText, setDraftText] = React.useState('')
      const [draftBusy, setDraftBusy] = React.useState(false)
      const [sendBusy, setSendBusy] = React.useState(false)
      const [note, setNote] = React.useState(null)

      const reserved = task.phase === 'reserved'
      const working = task.phase === 'working'
      const held = reserved || working
      const takenByOther = task.phase === 'taken_by_other'

      const run = async (action, path, body, label) => {
        if (busy) return
        setBusy(action)
        setError(null)
        setNote(null)
        try {
          const result = await postJson(path, body)
          if (result && result.ok === false) {
            throw new Error(result.message || result.error || (label + '失败'))
          }
          await props.onRefresh()
        } catch (err) {
          setError(label + '失败：' + errorText(err, '未知错误'))
        } finally {
          setBusy(null)
        }
      }

      const onStart = () => run('start', 'feishu-bridge/start', { eventId: task.eventId, sessionId }, '开工')
      const onRelease = () => run('release', 'feishu-bridge/release', {
        eventId: task.eventId,
        reason: 'released from the DSH panel',
      }, '退回')

      const openEditor = async () => {
        if (editorOpen) { setEditorOpen(false); return }
        setEditorOpen(true)
        setDraftBusy(true)
        setNote(null)
        try {
          const result = await postJson('feishu-bridge/draft', { eventId: task.eventId, sessionId })
          if (result && result.ok && typeof result.text === 'string') setDraftText(result.text)
          else if (result && result.ok === false) setNote(result.message || result.error || '草稿读不出来')
        } catch (err) {
          setError('读草稿失败：' + errorText(err, '未知错误'))
        } finally {
          setDraftBusy(false)
        }
      }

      const sendReport = async () => {
        if (sendBusy) return
        setSendBusy(true)
        setError(null)
        setNote(null)
        try {
          const result = await postJson('feishu-bridge/report', {
            eventId: task.eventId,
            body: draftText,
            workspace: task.workspace || undefined,
          })
          if (!result || result.ok !== true) {
            throw new Error((result && (result.message || result.error)) || '交付失败')
          }
          // 成功但带"部分没做成"的信息要显式告诉人（不再一律报"已完成"）。
          const warnings = []
          if (result.finishUnsupported) warnings.push('这台机器的 bridge 太旧，产物没登记进账本（升级 bridge 后重试可补登）')
          else if (result.finishTerminal) warnings.push('账本里这个任务已经不在跑了（' + String(result.finishError || '已收口') + '），这次只把消息发了出去')
          else if (result.finishError) warnings.push('任务账本收尾失败：' + String(result.finishError))
          if (result.acknowledged === false) warnings.push('事件没能收尾（' + String(result.ackError || '未知原因') + '）')
          if (result.duplicate) warnings.push('这句话之前已经排过队了（幂等键命中，不会重复发）')
          if (warnings.length > 0 && props.onNotice) props.onNotice(warnings.join('；'))
          setEditorOpen(false)
          setDraftText('')
          await props.onRefresh()
        } catch (err) {
          setError('回填失败：' + errorText(err, '未知错误'))
        } finally {
          setSendBusy(false)
        }
      }

      return h('div', { style: props.first ? styles.firstRow : styles.row },
        h('div', { style: styles.title }, task.title || '未命名任务'),
        h('div', { style: styles.meta },
          h('span', { style: styles.badge }, sourceLabel(task.source)),
          h('span', null, chatLabel(task.chatId)),
          task.attempts > 1 ? h('span', null, '第 ' + String(task.attempts) + ' 次') : null,
          reserved
            ? h('span', { style: { ...styles.badge, ...styles.badgeWarn } }, '面板保留 ' + countdown(task.reserveRemainingMs))
            : null,
          working
            ? h('span', { style: styles.badge },
              '在办' + (task.leaseUntil ? ' · 租约剩 ' + countdown(task.leaseUntil - Date.now()) : ''))
            : null,
          takenByOther ? h('span', { style: { ...styles.badge, ...styles.badgeWarn } }, '已被自动干活端接走') : null,
          !held && !takenByOther ? h('span', { style: styles.badge }, '待领') : null),
        reserved
          ? h('div', { style: styles.actions },
            sessionWork
              ? h('button', {
                type: 'button',
                style: { ...styles.button, ...styles.buttonPrimary },
                disabled: Boolean(busy) || !sessionId,
                title: sessionId ? '在这个会话里开工：切换到任务目录并写入任务说明' : '需要先打开一个会话',
                onClick: onStart,
              }, busy === 'start' ? '开工中…' : '领取并开工')
              : h('span', { style: styles.note },
                '当前设置不占用会话：批准后由干活端在独立目录执行，你现在的会话不受影响'),
            h('button', {
              type: 'button',
              style: { ...styles.button, ...styles.buttonDanger },
              disabled: Boolean(busy),
              onClick: onRelease,
            }, busy === 'release' ? '退回中…' : '退回给机器'))
          : null,
        working
          ? h('div', { style: styles.actions },
            h('span', { style: styles.badge }, '已开工 · 这个会话'),
            h('button', {
              type: 'button',
              style: { ...styles.button, ...styles.buttonPrimary },
              disabled: sendBusy,
              onClick: openEditor,
            }, editorOpen ? '收起回填' : '回填并发送'))
          : null,
        working && editorOpen
          ? h('div', { style: styles.editor },
            draftBusy
              ? h('span', { style: styles.note }, '正在读取会话里最后一条回复…')
              : h('textarea', {
                style: styles.textarea,
                value: draftText,
                placeholder: '写回飞书的内容（默认取会话里最后一条回复，可改）',
                onChange: event => setDraftText(event.target.value),
              }),
            h('div', { style: styles.actions },
              h('button', {
                type: 'button',
                style: { ...styles.button, ...styles.buttonPrimary },
                disabled: sendBusy || draftBusy || !draftText.trim(),
                onClick: sendReport,
              }, sendBusy ? '发送中…' : '发送到飞书'),
              h('button', {
                type: 'button',
                style: styles.button,
                disabled: sendBusy,
                onClick: () => setEditorOpen(false),
              }, '取消')),
            h('span', { style: styles.note },
              '发送成功 = 入队飞书 → 收尾账本（含产物登记）→ 释放这条活；任何一步失败都会留在这条上让你重试。'))
          : null,
        note ? h('div', { style: styles.noteWarn }, note) : null,
        error ? h('div', { style: styles.noteError }, error) : null)
    }

    /**
     * 精简面板只使用精简 GET 的约定字段：
     * pluginVersion / settings.lite / bridge / worker / health / counts / approvals / tasks。
     * 写动作只有 decision；不读取会话，也不自动跳过。
     */
    function cardTitle(item) {
      const title = String((item && item.title) || '').trim() || '未命名任务'
      const cardNo = item && item.cardNo !== null && item.cardNo !== undefined
        ? String(item.cardNo).trim()
        : ''
      return cardNo ? '#' + cardNo + ' ' + title : title
    }

    function taskSummary(task) {
      return cardTitle(task) + '\n未经授权，不得执行或对外转发。'
    }

    async function copyText(text) {
      try {
        if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text)
          return true
        }
      } catch { /* 落到下面的兜底 */ }
      try {
        if (typeof document === 'undefined') return false
        const area = document.createElement('textarea')
        area.value = text
        area.style.position = 'fixed'
        area.style.opacity = '0'
        document.body.appendChild(area)
        area.select()
        const ok = document.execCommand && document.execCommand('copy')
        document.body.removeChild(area)
        return Boolean(ok)
      } catch {
        return false
      }
    }

    async function postDecision(body) {
      const response = await fetch(new URL('feishu-bridge/decision', document.baseURI).toString(), {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
      })
      let payload = null
      try { payload = await response.json() } catch { payload = null }
      if (payload && typeof payload === 'object') return payload
      throw new Error('HTTP ' + String(response.status))
    }

    function LiteTaskRow(props) {
      const task = props.task
      const taken = task.phase === 'taken'
      const waited = waitedLabel(task.waitingSeconds)
      return h('div', { style: props.first ? styles.firstRow : styles.row },
        h('div', { style: styles.title }, cardTitle(task)),
        h('div', { style: styles.meta },
          h('span', { style: styles.badge }, taken ? '已接手' : '待接手'),
          waited ? h('span', null, waited) : null),
        h('div', { style: styles.actions },
          taken
            ? h('span', { style: styles.note }, '去工作台继续跟进交付')
            : h('button', {
              type: 'button',
              style: { ...styles.button, ...styles.buttonPrimary, ...(props.busy ? { opacity: 0.6 } : {}) },
              disabled: props.busy,
              onClick: () => props.onTake(task),
            }, props.busyKey === String(task.taskId) + ':take' ? '接手处理中…' : '我来接手'),
          h('button', {
            type: 'button',
            style: styles.button,
            onClick: () => props.onCopy(task),
          }, '复制摘要')))
    }

    function LiteApprovalRow(props) {
      const card = props.card
      const waited = waitedLabel(card.waitingSeconds)
      return h('div', { style: props.first ? styles.firstRow : styles.row },
        h('div', { style: styles.title }, cardTitle(card)),
        h('div', { style: styles.meta },
          h('span', { style: styles.badge }, '待批'),
          waited ? h('span', null, waited) : null),
        h('div', { style: styles.actions },
          h('button', {
            type: 'button',
            style: { ...styles.button, ...styles.buttonPrimary, ...(props.busy ? { opacity: 0.6 } : {}) },
            disabled: props.busy,
            onClick: () => props.onDecide(card, 'approve'),
          }, props.busyKey === String(card.taskId) + ':approve' ? '批准中…' : '批准派发'),
          h('button', {
            type: 'button',
            style: { ...styles.button, ...styles.buttonDanger, ...(props.busy ? { opacity: 0.6 } : {}) },
            disabled: props.busy,
            onClick: () => props.onDecide(card, 'reject'),
          }, props.busyKey === String(card.taskId) + ':reject' ? '处理中…' : '不批准')))
    }

    function LiteSection(props) {
      const items = Array.isArray(props.items) ? props.items : []
      const shown = props.showAll ? items : items.slice(0, MAX_ROWS)
      return h('div', { style: styles.section },
        h('div', { style: styles.sectionHead },
          h('span', { style: styles.sectionTitle }, String(props.title) + '（' + String(items.length) + '）'),
          props.note ? h('span', { style: styles.note }, props.note) : null,
          items.length > MAX_ROWS
            ? h('button', {
              type: 'button',
              style: { ...styles.button, marginLeft: 'auto' },
              onClick: props.onToggleAll,
            }, props.showAll ? '收起列表' : '查看全部（' + String(items.length) + '）')
            : null),
        shown.map((item, index) => props.renderRow(item, index)))
    }

    function LitePanel(props) {
      const data = props.data || {}
      const bridge = data.bridge || {}
      const worker = data.worker || {}
      const counts = data.counts || {}
      const approvals = Array.isArray(data.approvals) ? data.approvals : []
      const tasks = Array.isArray(data.tasks) ? data.tasks : []
      const pendingTasks = tasks.filter(task => task && task.phase === 'pending')
      const takenTasks = tasks.filter(task => task && task.phase === 'taken')
      const pendingCount = Number(counts.pending) || 0
      const heldCount = Number(counts.held) || 0
      const approvalCount = Number(counts.pendingApproval) || 0
      const attentionCount = Number(counts.attention) || 0
      const elsewhereCount = Number(counts.elsewhere) || 0
      const [expanded, setExpanded] = React.useState(true)
      const [showAll, setShowAll] = React.useState(false)
      const [busy, setBusy] = React.useState(null)
      const [notice, setNotice] = React.useState(null)
      const busyKey = busy ? String(busy.taskId) + ':' + String(busy.action) : ''

      const decide = async (item, action) => {
        if (busy) return
        setBusy({ taskId: item.taskId, action })
        setNotice(null)
        let next = null
        try {
          const result = await postDecision({
            taskId: item.taskId,
            revision: item.revision,
            action,
          })
          if (!result || result.ok !== true) {
            throw new Error((result && result.message) || '未知原因')
          }
          next = {
            ok: true,
            text: action === 'approve' ? '已批准派发'
              : action === 'reject' ? '已不批准' : '已接手，去工作台继续跟进',
          }
        } catch (error) {
          next = { ok: false, text: '操作失败：' + errorText(error, '未知错误') }
        }
        setBusy(null)
        setNotice(next)
        if (props.onRefresh) {
          try {
            await props.onRefresh()
          } catch (error) {
            setNotice({ ok: false, text: '刷新失败：' + errorText(error, '未知错误') })
          }
        }
      }

      const copySummary = async task => {
        const ok = await copyText(taskSummary(task))
        setNotice(ok
          ? { ok: true, text: '摘要已复制' }
          : { ok: false, text: '复制失败：浏览器拦了剪贴板，请手动选中标题与卡号' })
      }

      if (bridge.ok !== true) {
        return h('div', { style: styles.pill, role: 'status' },
          h('span', { style: dotStyle('warn') }),
          h('span', { style: styles.badgeWarn }, '飞书桥 · ' + bridgeReason(bridge.reason)),
          h('span', { style: styles.note }, 'v' + String(data.pluginVersion || '?')))
      }

      if (approvals.length === 0 && pendingTasks.length === 0 && takenTasks.length === 0
          && attentionCount === 0 && elsewhereCount === 0) {
        return h('div', {
          style: { ...styles.pill, flexDirection: 'column', alignItems: 'flex-start' },
          role: 'status',
          title: 'bridge schema ' + String(bridge.schema),
        },
        h('span', { style: { display: 'inline-flex', alignItems: 'center', gap: '8px' } },
          h('span', { style: dotStyle('active') }),
          h('span', null, '飞书桥 · 已连接')),
        h('span', { style: styles.note }, '无待批或待接手；后台任务请看工作台。'),
        h('span', { style: styles.note }, 'v' + String(data.pluginVersion || '?')))
      }

      const workerText = worker.online === true
        ? '后台执行端在线'
        : '后台执行端离线，后台任务会排队；请到工作台查看。'
      return h('div', { style: styles.wrap, role: 'status' },
        h('div', { style: styles.card },
          h('div', { style: { ...styles.header, flexWrap: 'wrap' } },
            h('span', {
              style: dotStyle(attentionCount > 0 ? 'warn'
                : ((approvals.length > 0 || pendingTasks.length > 0) ? 'active' : 'idle')),
            }),
            h('span', null, '飞书桥 · 待批 ' + String(approvalCount)
              + ' · 待接手 ' + String(pendingCount)
              + (heldCount > 0 ? ' · 已接手 ' + String(heldCount) : '')
              + (attentionCount > 0 ? ' · 待核查 ' + String(attentionCount) : '')),
            h('span', { style: styles.note }, 'v' + String(data.pluginVersion || '?')),
            h('button', {
              type: 'button',
              style: { ...styles.button, marginLeft: 'auto' },
              onClick: () => setExpanded(value => !value),
            }, expanded ? '收起' : '展开')),
          h('div', { style: styles.note }, workerText),
          notice ? h('div', { style: notice.ok ? styles.note : styles.noteError }, notice.text) : null,
          expanded
            ? h('div', { style: styles.sections },
              approvals.length > 0
                ? h(LiteSection, {
                  key: 'approvals',
                  title: '待批',
                  note: '批准后派发',
                  items: approvals,
                  showAll,
                  onToggleAll: () => setShowAll(value => !value),
                  renderRow: (card, index) => h(LiteApprovalRow, {
                    key: 'approval:' + String(card.taskId),
                    card,
                    first: index === 0,
                    busy: Boolean(busy),
                    busyKey,
                    onDecide: decide,
                  }),
                })
                : null,
              pendingTasks.length > 0
                ? h(LiteSection, {
                  key: 'pending',
                  title: '待接手',
                  note: '接手后到工作台继续',
                  items: pendingTasks,
                  showAll,
                  onToggleAll: () => setShowAll(value => !value),
                  renderRow: (task, index) => h(LiteTaskRow, {
                    key: 'task:' + String(task.taskId),
                    task,
                    first: index === 0,
                    busy: Boolean(busy),
                    busyKey,
                    onTake: item => decide(item, 'take'),
                    onCopy: copySummary,
                  }),
                })
                : null,
              takenTasks.length > 0
                ? h(LiteSection, {
                  key: 'taken',
                  title: '已接手待交付',
                  note: '去工作台继续跟进',
                  items: takenTasks,
                  showAll,
                  onToggleAll: () => setShowAll(value => !value),
                  renderRow: (task, index) => h(LiteTaskRow, {
                    key: 'task:' + String(task.taskId),
                    task,
                    first: index === 0,
                    busy: Boolean(busy),
                    busyKey,
                    onTake: item => decide(item, 'take'),
                    onCopy: copySummary,
                  }),
                })
                : null,
              attentionCount > 0
                ? h('div', { style: styles.section },
                  h('div', { style: styles.sectionHead },
                    h('span', { style: styles.sectionTitle }, '待核查异常（' + String(attentionCount) + '）')),
                  h('div', { style: styles.note }, '请到工作台核对；面板不展示正文或来源群。'))
                : null,
              elsewhereCount > 0
                ? h('div', { style: styles.note },
                  '另有 ' + String(elsewhereCount) + ' 条在别处处理中，本面板不重复显示。')
                : null)
            : null))
    }

    function healthLines(data) {
      // 返回 { text, warn }：常驻故障是警告色，一次性通知是普通色（见 Panel 的渲染）。
      const lines = []
      const health = (data && data.health) || {}
      if (data && data.dshVersionKnown === false) {
        // 探不到版本 ≠ 已适配：宁可说不知道，也不假装通过。
        lines.push({ warn: true, text: '宿主版本未知（插件没探到 DSH 版本，无法确认适配；'
          + '实测版本是 ' + String(data.testedWith || '?') + '）' })
      } else if (data && data.dshTested === false) {
        lines.push({ warn: true, text: 'DSH ' + String(data.dshVersion || '?')
          + ' 未适配（本插件只在 ' + String(data.testedWith || '?') + ' 上实测过）' })
      }
      // 常驻故障（状态文件写不进/监听不可用）警告色；一次性通知（"租约到期已交还队列"）
      // 普通色，且由插件侧的 15 分钟 TTL 自己消失——两者不能抢同一个位置。
      const workspace = health.workspace
      if (workspace && workspace.supported === false) {
        lines.push({ text: '任务工作区没有登记进 DSH（' + String(workspace.detail || '原因未知')
          + '）：任务仍落在 ' + String(workspace.path || '') + '，只是不在工作区列表里' })
      }
      // 默认把活交给自动干活端：它不在线时 worker 活会排队，必须在面板上说清（不然就是
      // "没人干也没人知道"）。
      if (data && data.worker && data.worker.online === false
          && data.settings && data.settings.sessionWork !== true
          && !(data.bridge && data.bridge.degraded === 'cli')) {
        const ago = data.worker.lastSeenAgoSec === null || data.worker.lastSeenAgoSec === undefined
          ? '从来没上线过'
          : ('最后在线 ' + String(data.worker.lastSeenAgoSec) + ' 秒前')
        lines.push({ warn: true, text: '自动干活端不在线（' + ago + '）：边界内的自动活会排队'
          + '；要马上干，把面板配置 sessionWork 打开后在会话里开工' })
      }
      if (health.lastError) lines.push({ text: String(health.lastError), warn: true })
      if (health.lastNotice) lines.push({ text: String(health.lastNotice), warn: false })
      if (health.registered === false
          && data && Array.isArray(data.tasks) && data.tasks.length > 0) {
        lines.push({ warn: true, text: '没有注册成 panel 消费者：bridge 可能太旧（不支持 --role panel），面板只能看、不能领' })
      }
      if (data && data.bridge && data.bridge.degraded === 'cli') {
        lines.push({ warn: true, text: '只读账本不可用，已退回 CLI 快照：卡片拿不到任务标题，其余功能照常' })
      }
      if (Number(data && data.orphanLeases) > 0) {
        lines.push({ warn: true, text: '本机有 ' + String(data.orphanLeases) + ' 条租约没有本地记录，租约到期后会自动回到队列' })
      }
      return lines
    }

    function Panel(props) {
      const sessionId = props && typeof props.sessionId === 'string' ? props.sessionId : ''
      const [state, setState] = React.useState({ phase: 'loading' })
      const [expanded, setExpanded] = React.useState(true)
      const [notice, setNotice] = React.useState(null)

      const load = React.useCallback(async () => {
        try {
          const url = new URL('feishu-bridge/status', document.baseURI).toString()
          const response = await fetch(url, { headers: { accept: 'application/json' }, cache: 'no-store' })
          if (!response.ok) throw new Error('HTTP ' + String(response.status))
          const data = await response.json()
          if (data && data.settings && data.settings.lite === true) {
            setState({ phase: 'ready', data })
          } else if (!data || data.ok !== true) {
            setState({ phase: 'error', message: 'Host 半不可用' })
          } else {
            setState({ phase: 'ready', data })
          }
        } catch (error) {
          setState({ phase: 'error', message: errorText(error, '未知错误') })
        }
      }, [])

      React.useEffect(() => {
        let alive = true
        let timer = null
        const tick = async () => {
          if (alive) await load()
          if (alive) timer = window.setTimeout(tick, POLL_MS)
        }
        tick()
        return () => { alive = false; if (timer) window.clearTimeout(timer) }
      }, [load])

      try {
        if (state.phase === 'loading') {
          return h('div', { style: styles.pill, role: 'status' },
            h('span', { style: styles.dot }),
            h('span', null, '飞书桥 · 连接中…'))
        }

        if (state.phase === 'error') {
          return h('div', {
            style: styles.pill,
            role: 'status',
            title: '面板只是读取状态，不影响 DSH；Host 半可能没有加载或路由未就绪。',
          },
            h('span', { style: dotStyle('warn') }),
            h('span', { style: styles.badgeWarn }, '飞书桥面板未连接：' + state.message),
            h('span', { style: styles.note }, '不影响 DSH'))
        }

        const data = state.data || {}
        if (data.settings && data.settings.lite === true) {
          return h(LitePanel, { data, onRefresh: load })
        }
        const bridge = data.bridge || {}
        const health = data.health || {}
        if (bridge.ok !== true) {
          const lines = healthLines(data)
          return h('div', { style: { ...styles.pill, flexDirection: 'column', alignItems: 'flex-start' }, role: 'status' },
            h('span', { style: { display: 'inline-flex', alignItems: 'center', gap: '8px' } },
              h('span', { style: dotStyle('warn') }),
              h('span', { style: styles.badgeWarn }, '飞书桥 · ' + bridgeReason(bridge.reason)),
              h('span', { style: styles.note }, 'v' + String(data.pluginVersion || '?'))),
            lines.map((line, index) => h('span', {
              key: String(index), style: line.warn ? styles.noteWarn : styles.note }, line.text)))
        }

        const allTasks = Array.isArray(data.tasks) ? data.tasks : []
        const approvals = Array.isArray(data.approvals) ? data.approvals : []
        const counts = data.counts || {}
        // 别的会话接手的活不在本会话重复显示；被机器/别的消费者领走的由 Host 半折成
        // counts.elsewhere，这里只汇总成一个数字，不摊成卡片（否则每个会话都在提示同一件事）。
        const tasks = allTasks.filter(task => {
          const owner = task && typeof task.sessionId === 'string' ? task.sessionId : ''
          if (!owner || !sessionId) return true
          return owner === sessionId
        })
        const elsewhere = (allTasks.length - tasks.length) + (Number(counts.elsewhere) || 0)
        const pending = Number(counts.pending) || 0
        const held = Number(counts.held) || 0
        const waitingApproval = approvals.length || Number(counts.pendingApproval) || 0
        const total = pending + held
        const lines = healthLines(data)

        // 「没回上」：消息在回话端失败/卡住（`message`/`attention` 事件、needs_attention 的
        // 消息与出站行）。它不是"我能领的活"，所以单独一条 warn，不混进"在办"的数字里。
        const attention = data.attention && typeof data.attention === 'object' ? data.attention : {}
        const attentionRows = Array.isArray(attention.rows) ? attention.rows : []
        const stuck = Number(attention.total) || 0
        const stuckEntries = Number(attention.entries) || 0
        // 一件事在账本里常常是三条记录（消息行 + dead 事件 + 派生待办）：显示按"事"数，
        // 括号里给账本条数，别让人以为有三个不同的问题。
        const stuckNote = stuckEntries > stuck ? ('（账本 ' + String(stuckEntries) + ' 条）') : ''

        // 「待批」是另一条队列（等主人点头），跟"可领的活"分开数：两件事混一个数字，
        // 就会出现"写着待办 0 条、其实有三张卡在等我批"。
        if (tasks.length === 0 && approvals.length === 0 && stuck === 0 && elsewhere === 0) {
          return h('div', {
            style: { ...styles.pill, flexDirection: 'column', alignItems: 'flex-start' },
            role: 'status',
            title: 'bridge schema ' + String(bridge.schema),
          },
          h('span', { style: { display: 'inline-flex', alignItems: 'center', gap: '8px' } },
            h('span', { style: styles.dot }),
            h('span', null, '飞书桥 · ',
              h('span', { style: { color: 'var(--dsw-alias-label-primary, #111827)' } }, '待办 0 条')),
            h('span', { style: styles.note }, 'v' + String(data.pluginVersion || '?'))),
          lines.map((line, index) => h('span', {
            key: String(index), style: line.warn ? styles.noteWarn : styles.note }, line.text)),
          notice ? h('span', { style: styles.noteWarn }, notice) : null)
        }

        // 有"没回上"但没活可领时，仍然给一个可展开的卡：光一行数字看不出是哪条、
        // 卡在哪（2026-12-15 真机：一条消息在回话端连挂 5 次变 dead，面板之前完全没提示）。
        // 只有"别处在办"时给一行小字，不摊卡片：这条活不归本会话管。
        if (tasks.length === 0 && approvals.length === 0 && stuck === 0 && elsewhere > 0) {
          return h('div', { style: styles.pill, role: 'status' },
            h('span', { style: dotStyle('active') }),
            h('span', null, '飞书桥 · 另有 ',
              h('strong', null, String(elsewhere)), ' 条在办（别处）'))
        }

        if (tasks.length === 0 && approvals.length === 0) {
          return h('div', { style: styles.wrap, role: 'status' },
            h('div', { style: styles.card },
              h('div', { style: styles.header },
                h('span', { style: dotStyle('warn') }),
                h('span', null, '飞书桥 · ',
                  h('strong', null, String(stuck)), ' 条没回上',
                  stuckNote ? h('span', { style: styles.note }, stuckNote) : null),
                h('button', {
                  type: 'button',
                  style: { ...styles.button, marginLeft: 'auto' },
                  onClick: () => setExpanded(value => !value),
                }, expanded ? '收起' : '展开')),
              lines.map((line, index) => h('div', {
                key: String(index), style: line.warn ? styles.noteWarn : styles.note }, line.text)),
              notice ? h('div', { style: styles.noteWarn }, notice) : null,
              elsewhere > 0
                ? h('div', { style: styles.note },
                  '另有 ' + String(elsewhere) + ' 条在办（别的会话或机器上接走的，本会话不重复提示）')
                : null,
              expanded
                ? attentionRows.slice(0, MAX_ROWS).map((row, index) => h(AttentionRow, {
                  key: 'attention:' + String(row.ref || index), row, first: index === 0,
                }))
                : h('div', { style: styles.note }, '展开看看是哪几条、卡在哪一步')))
        }

        return h('div', { style: styles.wrap, role: 'status' },
          h('div', { style: styles.card },
            h('div', { style: styles.header },
              h('span', { style: dotStyle(held > 0 ? 'active' : ((waitingApproval > 0 || stuck > 0) ? 'warn' : 'idle')) }),
              h('span', null, '飞书桥 · ',
                waitingApproval > 0 ? ['待批 ', h('strong', null, String(waitingApproval)), ' 条 · '] : null,
                stuck > 0 ? ['没回上 ', h('strong', null, String(stuck)), ' 条' + stuckNote + ' · '] : null,
                '在办 ', h('strong', null, String(total)), ' 条',
                held > 0 ? '（面板保留 ' + String(held) + '）' : ''),
              h('button', {
                type: 'button',
                style: { ...styles.button, marginLeft: 'auto' },
                onClick: () => setExpanded(value => !value),
              }, expanded ? '收起' : '展开')),
            lines.map((line, index) => h('div', {
              key: String(index), style: line.warn ? styles.noteWarn : styles.note }, line.text)),
            notice ? h('div', { style: styles.noteWarn }, notice) : null,
            elsewhere > 0
              ? h('div', { style: styles.note },
                '另有 ' + String(elsewhere) + ' 条在办（别的会话或机器上接走的，本会话不重复提示）')
              : null,
            health.hold ? h('div', { style: styles.note }, 'bridge 处于「下班」状态：面板不会领新活') : null,
            expanded
              ? attentionRows.slice(0, MAX_ROWS).map((row, index) => h(AttentionRow, {
                key: 'attention:' + String(row.ref || index),
                row,
                first: index === 0,
              }))
              : null,
            expanded
              ? approvals.slice(0, MAX_ROWS).map((card, index) => h(ApprovalRow, {
                key: 'approval:' + card.taskId,
                card,
                first: index === 0 && attentionRows.length === 0,
                onRefresh: load,
              }))
              : null,
            expanded
              ? tasks.slice(0, MAX_ROWS).map((task, index) => h(TaskRow, {
                key: String(task.eventId),
                task,
                sessionId,
                sessionWork: Boolean(data && data.settings && data.settings.sessionWork),
                first: approvals.length === 0 && attentionRows.length === 0 && index === 0,
                onRefresh: load,
                onNotice: message => setNotice(message),
              }))
              : null))
      } catch (error) {
        return null
      }
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        try {
          ctx.slots.inject('conversation.input.dock', () => ctx.slots.register({
            name: 'conversation.input.dock',
            id: 'feishu-bridge-inbox',
            order: 30,
          }, Panel))
        } catch (error) {
          console.warn('[feishu-bridge] 客户端槽位不可用，面板不出现（DSH 其余功能不受影响）：', error)
        }
      },
    }
  },
})
