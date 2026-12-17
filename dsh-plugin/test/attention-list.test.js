/**
 * 「没回上」那一栏的纯函数测试。
 *
 * 为什么这些用例值钱：面板过去**只**看 work 事件，一条消息在回话端连挂 5 次变 dead、
 * 桥再派生一条 attention 待办，面板仍然写着"待办 0 条"（2026-12-15 真机）。
 * 口径必须与 `bridge/store.py:Store.attention_items` 一致；展示上还要把同一次失败的
 * 三条账本记录（消息行 + dead 事件 + 派生待办）**归并成一行**，否则面板会显示三个一模一样的问题。
 */
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { ATTENTION_ROW_LIMIT, summarizeAttention } from '../index.js'

const GROUPS = [{ chat_id: 'oc_demo1', name: '示例群' }]

test('summarizeAttention: 三类来源压平；同一消息的派生记录归并进主行', () => {
  const { total, entries, rows, truncated } = summarizeAttention({
    inbox: [{ id: 'om_demo1', chat_id: 'oc_demo1', error: 'External consumer failed: AgentFailed', received_at: 1797300409.6, text: '帮我查一下' }],
    outbox: [{ row_id: 42, chat_id: 'oc_demo1', state: 'needs_attention', error: 'The message was withdrawn.', created_at: 1797300500, body: '进度' }],
    events: [{ id: 77, kind: 'message', state: 'dead', attempts: 5, error: 'AgentFailed', created_at: 1797300600, payload: '{"message_id":"om_demo1"}' }],
    groups: GROUPS,
    texts: [{ id: 'om_demo1', chat_id: 'oc_demo1', text: '原始正文' }],
  })
  // 消息行 + dead 事件是同一条来源消息 → 一行；出站行没有 inbox_id → 自己一行
  assert.equal(total, 2)
  assert.equal(entries, 3)
  assert.equal(truncated, false)
  assert.deepEqual(rows.map(row => row.ref), ['inbox:om_demo1', 'outbox:42'])
  assert.deepEqual(rows.map(row => row.kind), ['消息', '出站'])
  assert.deepEqual(rows[0].also, [{ ref: 'event:77', kind: '待办', state: 'dead', attempts: 5 }])
  assert.equal(rows[0].attempts, 5)
  // payload 里没有 chat_id 时，用来源消息补会话，别显示"会话未知"
  assert.equal(rows[0].chatId, 'oc_demo1')
  assert.equal(rows[0].chatName, '示例群')
})

test('summarizeAttention: 一次失败的三条记录（消息 + dead + 待办）只显示一行，ref 一个不丢', () => {
  const { total, entries, rows } = summarizeAttention({
    inbox: [{ id: 'om_demo2', chat_id: 'oc_demo1', error: 'External consumer failed: AgentFailed', received_at: 1797300409, text: '同一句话' }],
    events: [
      { id: 526, kind: 'message', state: 'dead', attempts: 5, error: 'AgentFailed', created_at: 1797300429, payload: '{"message_id":"om_demo2"}' },
      { id: 527, kind: 'attention', state: 'pending', attempts: 0, error: '', created_at: 1797300738, payload: '{"message_id":"om_demo2","error":"AgentFailed","state":"needs_attention"}' },
    ],
    groups: GROUPS,
    texts: [{ id: 'om_demo2', chat_id: 'oc_demo1', text: '同一句话' }],
  })
  assert.equal(total, 1)
  assert.equal(entries, 3)
  assert.equal(rows.length, 1)
  assert.equal(rows[0].ref, 'inbox:om_demo2')
  assert.deepEqual(rows[0].also.map(item => item.ref), ['event:526', 'event:527'])
  assert.deepEqual(rows[0].also.map(item => item.state), ['dead', 'pending'])
  // 主行没有原因时，取派生行里第一个有原因的值
  assert.equal(rows[0].reason, 'External consumer failed: AgentFailed')
})

test('summarizeAttention: 出站行带 inbox_id 时并入同一条来源消息', () => {
  const { total, entries, rows } = summarizeAttention({
    inbox: [{ id: 'om_demo3', chat_id: 'oc_demo1', error: 'x', received_at: 1797300409, text: '正文' }],
    outbox: [{ row_id: 7, inbox_id: 'om_demo3', chat_id: 'oc_demo1', state: 'needs_attention', error: 'send failed', created_at: 1797300500, body: '回了一半' }],
    events: [],
    groups: GROUPS,
  })
  assert.equal(total, 1)
  assert.equal(entries, 2)
  assert.equal(rows[0].ref, 'inbox:om_demo3')
  assert.deepEqual(rows[0].also.map(item => item.ref), ['outbox:7'])
})

test('summarizeAttention: 上限只截列表，total 是按事归并后的条数', () => {
  const inbox = Array.from({ length: 9 }, (_, index) => ({
    id: 'om_demo' + String(index), chat_id: 'oc_demo1', error: 'x', received_at: 1797300409, text: 't',
  }))
  const { total, entries, rows, truncated } = summarizeAttention({ inbox, groups: GROUPS }, 3)
  assert.equal(total, 9)
  assert.equal(entries, 9)
  assert.equal(rows.length, 3)
  assert.equal(truncated, true)
})

test('summarizeAttention: 会话名优先，缺名退回 chat_id；空白被压平', () => {
  const { rows } = summarizeAttention({
    inbox: [{ id: 'om_a', chat_id: 'oc_demo1', error: '', received_at: 1797300409, text: '  第一行\n第二行  ' }],
    outbox: [{ row_id: 1, chat_id: 'oc_unknown', state: 'outcome_unknown', error: '', created_at: 1797300409, body: 'b' }],
    groups: GROUPS,
  })
  assert.equal(rows[0].chatName, '示例群')
  assert.equal(rows[0].preview, '第一行 第二行')
  assert.equal(rows[1].chatName, '')
  assert.equal(rows[1].chatId, 'oc_unknown')
  assert.equal(rows[1].state, '结果未知')
})

test('summarizeAttention: payload 不是合法 JSON 也不抛（按独立待办展示）', () => {
  const { total, rows } = summarizeAttention({
    events: [{ id: 5, state: 'dead', error: 'AgentFailed', created_at: 1797300409, payload: 'not-json' }],
    groups: GROUPS,
  })
  assert.equal(total, 1)
  assert.equal(rows[0].ref, 'event:5')
  assert.equal(rows[0].preview, '')
  assert.equal(rows[0].chatId, '')
})

test('summarizeAttention: 空输入 = 0 条，不抛', () => {
  for (const input of [undefined, null, {}, { inbox: null, outbox: 3, events: 'x' }]) {
    const result = summarizeAttention(input)
    assert.equal(result.total, 0)
    assert.equal(result.entries, 0)
    assert.deepEqual(result.rows, [])
    assert.equal(result.truncated, false)
  }
})

test('summarizeAttention: 预览超过 60 字截断并加省略号', () => {
  const long = '一'.repeat(80)
  const { rows } = summarizeAttention({
    inbox: [{ id: 'om_long', chat_id: 'oc_demo1', error: '', received_at: 1797300409, text: long }],
  })
  assert.equal(rows[0].preview.length, 61)
  assert.ok(rows[0].preview.endsWith('…'))
})

test('ATTENTION_ROW_LIMIT: 面板最多展开这么多条（与 bridge 的展示口径一致）', () => {
  assert.equal(ATTENTION_ROW_LIMIT, 5)
})
