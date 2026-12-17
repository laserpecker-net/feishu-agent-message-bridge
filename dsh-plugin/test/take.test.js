/**
 * 「接手」的纯函数测试（lite 模式点「复制」= 把派发事件收口）。
 *
 * 为什么值钱：2026-12-16 真机，批卡后 bridge 派了一条 `scope=owner` 的 work 事件；
 * 面板「复制」只复制文本、没有动账本，于是同一个任务在**每个会话**的输入框上方一直提示。
 * 这条路径只在"还能接"的时候才该动账本（claim → note → ack），已经 done/dead 的不能抢。
 */
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { takeableEvent } from '../index.js'

const SNAPSHOT = {
  ok: true,
  events: [
    { id: 531, state: 'pending', payload: '{"task_id":"tsk_demo1","chat_id":"oc_demo1"}' },
    { id: 532, state: 'leased', payload: '{"task_id":"tsk_demo2","chat_id":"oc_demo1"}' },
    { id: 533, state: 'done', payload: '{"task_id":"tsk_demo3"}' },
    { id: 534, state: 'dead', payload: 'not-json' },
  ],
}

test('takeableEvent: pending 的活能接，并带回 task_id / chat_id', () => {
  const plan = takeableEvent(SNAPSHOT, 531)
  assert.equal(plan.ok, true)
  assert.equal(plan.taskId, 'tsk_demo1')
  assert.equal(plan.chatId, 'oc_demo1')
})

test('takeableEvent: 已被别人领走（leased）仍然能精确接手', () => {
  // 人工精确领取不受 scope 宽限限制，这是 bridge 的既定语义（store.py:1692）。
  const plan = takeableEvent(SNAPSHOT, 532)
  assert.equal(plan.ok, true)
  assert.equal(plan.taskId, 'tsk_demo2')
})

test('takeableEvent: 已经 done / dead 的不再接手（否则等于抢别人的收口）', () => {
  for (const eventId of [533, 534]) {
    const plan = takeableEvent(SNAPSHOT, eventId)
    assert.equal(plan.ok, false)
    assert.equal(plan.error, 'not-pending')
  }
})

test('takeableEvent: 不在队列里 / 参数不对 / 读不到账本都给可读原因，不抛', () => {
  assert.equal(takeableEvent(SNAPSHOT, 9999).error, 'not-pending')
  assert.equal(takeableEvent(SNAPSHOT, Number.NaN).error, 'eventId-required')
  const missing = takeableEvent({ ok: false, reason: 'db-missing' }, 531)
  assert.equal(missing.ok, false)
  assert.equal(missing.error, 'bridge-unavailable')
  assert.match(missing.message, /db-missing/)
  assert.equal(takeableEvent(null, 531).error, 'bridge-unavailable')
})
