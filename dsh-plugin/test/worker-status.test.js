import test from 'node:test'
import assert from 'node:assert/strict'

import { summarizeWorker, WORKER_ONLINE_MS } from '../index.js'

const now = 1_800_000_000_000
const seen = (offsetMs) => (now - offsetMs) / 1000

test('干活端在阈值内算在线', () => {
  const result = summarizeWorker([{ name: 'dsh-worker', kind: 'dsh', role: 'worker', last_seen_at: seen(5000) }], now)
  assert.equal(result.online, true)
  assert.equal(result.name, 'dsh-worker')
  assert.equal(result.lastSeenAgoSec, 5)
})

test('超过阈值算离线，并给出多久前', () => {
  const result = summarizeWorker([{ name: 'dsh-worker', kind: 'dsh', role: 'worker', last_seen_at: seen(WORKER_ONLINE_MS + 60000) }], now)
  assert.equal(result.online, false)
  assert.equal(result.lastSeenAgoSec, Math.round((WORKER_ONLINE_MS + 60000) / 1000))
})

test('没有 worker 消费者就是不在线（不是"未知"）', () => {
  const result = summarizeWorker([{ name: 'dsh-panel', kind: 'dsh', role: 'panel', last_seen_at: seen(1000) }], now)
  assert.equal(result.online, false)
  assert.equal(result.lastSeenAgoSec, null)
})

test('多个 worker 取最后在线的那台', () => {
  const result = summarizeWorker([
    { name: 'a', kind: 'dsh', role: 'worker', last_seen_at: seen(120000) },
    { name: 'b', kind: 'dsh', role: 'worker', last_seen_at: seen(3000) },
  ], now)
  assert.equal(result.name, 'b')
  assert.equal(result.online, true)
})
