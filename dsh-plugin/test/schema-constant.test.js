import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

import { EXPECTED_BRIDGE_SCHEMA } from '../index.js'

// 2026-12-09 圆桌：v13 迁移后插件常量还停在 12，面板静默退化（待批卡恒空、scope 丢失）。
// 这条测试盯住"两处版本常量必须相等"，别再让跨语言常量漂移。
test('插件的账本 schema 常量与 bridge/store.py 一致', () => {
  const storePy = fileURLToPath(new URL('../../bridge/store.py', import.meta.url))
  const source = readFileSync(storePy, 'utf8')
  const match = source.match(/SCHEMA_VERSION = (\d+)/)
  assert.ok(match, '在 bridge/store.py 里找不到 SCHEMA_VERSION')
  assert.equal(EXPECTED_BRIDGE_SCHEMA, Number(match[1]))
})

test('复制任务包不再教人用 events reply 回填 work 事件（那条命令必失败）', () => {
  const client = fileURLToPath(new URL('../client.js', import.meta.url))
  const source = readFileSync(client, 'utf8')
  assert.equal(source.includes('events reply'), false,
    'work 事件没有 reply 通道；回填要走 say + task finish + events ack')
})

test('复制=接手文案：先注册 dsh-manual（幂等），且 finish 用 --keep-event 留给 ack 收口', () => {
  const client = fileURLToPath(new URL('../client.js', import.meta.url))
  const source = readFileSync(client, 'utf8')
  // taken 分支（面板已接手、事件 done）仍要能 say：新机器上 dsh-manual 未必注册过。
  const takenBlock = source.slice(source.indexOf('if (taken) {'), source.indexOf("lines.push('① 领走这条活"))
  assert.match(takenBlock, /events register --consumer dsh-manual/)
  // 非 taken 分支：claim 后要显式 ack，因此 finish 不能先把事件关成 done。
  const manualBlock = source.slice(source.indexOf("lines.push('① 领走这条活"))
  assert.match(manualBlock, /task finish[\s\S]*--keep-event/)
  assert.match(manualBlock, /events ack --consumer dsh-manual/)
})
