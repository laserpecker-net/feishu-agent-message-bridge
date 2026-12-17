import assert from 'node:assert/strict'
import { chmodSync, mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { apply } from '../index.js'

/**
 * 用假 CLI 钉住收尾顺序这条合同：say → task finish → ack。
 * 不碰真 bridge：`bridgeCommand` 指向本测试自己写的假可执行文件。
 */
const FAKE = `#!/usr/bin/env node
const fs = require('node:fs')
const args = process.argv.slice(2)
fs.appendFileSync(process.env.FAKE_LOG, args.join(' ') + '\\n')
const line = args.join(' ')
const out = value => { process.stdout.write(JSON.stringify(value) + '\\n') }
if (/events register/.test(line)) out({ ok: true })
else if (/events claim/.test(line)) out({ count: 1, events: [{ id: 7, claim_token: 'tok-7', lease_until: Date.now() / 1000 + 7200, payload: { task_id: 'tsk_7' } }] })
else if (/events list/.test(line) && /--event 42/.test(line)) out({ count: 1, events: [{ id: 42, state: 'leased', consumer: process.env.FAKE_CONSUMER || 'dsh-panel' }] })
else if (/events list/.test(line) && /--state pending,leased/.test(line)) out({ count: 1, events: [{ id: 7, kind: 'work', state: 'pending', next_due: 0, attempts: 0, payload: { task_id: 'tsk_7' } }] })
else if (/events list/.test(line)) out({ count: 0, events: [] })
else if (/events say/.test(line)) out({ ok: true, duplicate: false, outbox_state: 'queued' })
else if (/task finish/.test(line)) {
  if (/--keep-event/.test(line) && process.env.FAKE_NO_KEEP === '1') { process.stderr.write('error: unrecognized arguments: --keep-event\\n'); process.exit(2) }
  if (process.env.FAKE_FINISH === 'fail') { process.stderr.write('fire: finish exploded\\n'); process.exit(1) }
  if (process.env.FAKE_FINISH === 'missing') { process.stderr.write("error: invalid choice: 'finish'\\n"); process.exit(2) }
  if (process.env.FAKE_FINISH === 'notrunning') { process.stdout.write(JSON.stringify({ ok: true, changed: false, state: 'open', reason: 'not-running', task: 'tsk_order' }) + String.fromCharCode(10)); process.exit(0) }
  if (process.env.FAKE_FINISH === 'refused') { process.stdout.write(JSON.stringify({ ok: false, error: 'state-refused', task: 'tsk_order' }) + String.fromCharCode(10)); process.exit(1) }
  out({ ok: true, changed: true, state: 'done', artifacts: { count: 0 } })
} else if (/events ack/.test(line)) {
  if (process.env.FAKE_ACK === 'fail') { process.stderr.write('nope\\n'); process.exit(1) }
  out({ ok: true })
} else if (/task note/.test(line)) out({ ok: true })
else out({ ok: true })
`

function seed({ dshHome, bridgeHome, logPath, seedClaim = true, workingStartedAt = null }) {
  mkdirSync(join(dshHome, 'feishu-bridge'), { recursive: true })
  const now = Date.now()
  const claims = seedClaim
    ? [workingStartedAt === null
      ? {
        eventId: 42, taskId: 'tsk_order', token: 'tok-42', claimedAt: now,
        leaseUntil: now + 3_600_000, phase: 'reserved', sessionId: null,
      }
      : {
        eventId: 42, taskId: 'tsk_order', token: 'tok-42', claimedAt: now,
        leaseUntil: now + 3_600_000, phase: 'working', sessionId: 'session-x',
        workspace: '/nonexistent-task-dir', startedAt: workingStartedAt,
      }]
    : []
  writeFileSync(join(dshHome, 'feishu-bridge', 'inbox-state.json'),
    JSON.stringify({ schema: 1, claims }))
  // 空 state.sqlite3：让直读得到 schema-mismatch，从而走 CLI 兜底路径（测的就是那条路）。
  writeFileSync(join(bridgeHome, 'state.sqlite3'), '')
  const bin = join(bridgeHome, 'fake-bridge')
  writeFileSync(bin, FAKE)
  chmodSync(bin, 0o755)
  process.env.FAKE_LOG = logPath
  process.env.FAKE_CONSUMER = 'dsh-panel'
  return bin
}

function fakeReq({ method = 'POST', body = '{}' } = {}) {
  const listeners = new Map()
  const req = {
    method,
    headers: { 'content-type': 'application/json' },
    on(event, cb) {
      const list = listeners.get(event) || []
      list.push(cb)
      listeners.set(event, list)
      return req
    },
    resume() {},
    destroy() {},
  }
  queueMicrotask(() => {
    for (const cb of listeners.get('data') || []) cb(Buffer.from(body))
    for (const cb of listeners.get('end') || []) cb()
  })
  return req
}

function fakeRes() {
  const res = {
    statusCode: 200, headers: {}, body: '', setHeader(n, v) { res.headers[String(n).toLowerCase()] = String(v) },
    end(chunk) { if (chunk !== undefined) res.body = String(chunk) },
  }
  return res
}

async function withHost(env, fn, options = {}) {
  const bridgeHome = mkdtempSync(join(tmpdir(), 'fake-bridge-home-'))
  const dshHome = mkdtempSync(join(tmpdir(), 'fake-dsh-home-'))
  const logPath = join(bridgeHome, 'calls.log')
  writeFileSync(logPath, '')
  const bin = seed({ dshHome, bridgeHome, logPath, ...options })
  process.env.DSH_HOME = dshHome
  Object.assign(process.env, env)
  const effects = []
  const routes = new Map()
  const ctx = {
    effect(fn) { const d = fn(); effects.push(d); return d },
    webServer: { register({ path, handler }) { routes.set(path, handler); return () => routes.delete(path) } },
    connection: { requestRejection: () => undefined },
    get: () => undefined,
  }
  const inbox = apply(ctx, {
    bridgeHome,
    bridgeCommand: [bin],
    pollMs: 60_000,
    reserveLimit: options.reserveLimit || 0,
    sessionWork: options.sessionWork === true,
    lite: options.lite === true,
  })
  try {
    await fn({ routes, logPath, dshHome, inbox })
  } finally {
    for (const d of effects.reverse()) { try { if (typeof d === 'function') d() } catch { /* ignore */ } }
    for (const key of ['FAKE_LOG', 'FAKE_FINISH', 'FAKE_MISSING', 'FAKE_ACK', 'FAKE_CONSUMER', 'FAKE_NO_KEEP']) delete process.env[key]
    delete process.env.DSH_HOME
  }
}

function callOrder(logPath) {
  return readFileSync(logPath, 'utf8').split('\n').filter(Boolean)
    .filter(line => /events (say|ack)|task finish/.test(line))
    .map(line => (/events say/.test(line) ? 'say' : /task finish/.test(line) ? 'finish' : 'ack'))
}

function readClaims(dshHome) {
  return JSON.parse(readFileSync(join(dshHome, 'feishu-bridge', 'inbox-state.json'), 'utf8')).claims
}

test('回填顺序是 say → finish → ack（这条是合同，不许反）', async () => {
  await withHost({}, async ({ routes, logPath, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    assert.equal(res.statusCode, 200)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, true)
    assert.equal(payload.acknowledged, true)
    assert.equal(payload.finished, true)
    assert.deepEqual(callOrder(logPath), ['say', 'finish', 'ack'])
    const finishLine = readFileSync(logPath, 'utf8').split('\n').find(line => /task finish/.test(line))
    assert.match(finishLine, /--keep-event/, 'report 还要 events ack，finish 不能先把事件关掉')
    assert.deepEqual(readClaims(dshHome), [])
  })
})

test('finish 失败：不 ack、条目保留、报 finish-failed（可重试）', async () => {
  await withHost({ FAKE_FINISH: 'fail' }, async ({ routes, logPath, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, false)
    assert.equal(payload.error, 'finish-failed')
    assert.equal(payload.queued, true)
    assert.deepEqual(callOrder(logPath), ['say', 'finish']) // 没有 ack
    assert.equal(readClaims(dshHome).length, 1)             // 条目还在，能重试
  })
})

test('ack 失败但租约仍在本机：保留条目并报 ack-failed（不悄悄丢）', async () => {
  await withHost({ FAKE_ACK: 'fail' }, async ({ routes, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, false)
    assert.equal(payload.error, 'ack-failed')
    assert.equal(readClaims(dshHome).length, 1)
  })
})

test('真实 CLI 的"已不在 running"（exit 0 + changed:false）：ack 掉但说清账本没落', async () => {
  await withHost({ FAKE_FINISH: 'notrunning' }, async ({ routes, logPath, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, true)
    assert.equal(payload.finished, false)          // 不许再报"已完成"
    assert.equal(payload.finishTerminal, true)
    assert.equal(payload.finishError, 'not-running:open')
    assert.deepEqual(callOrder(logPath), ['say', 'finish', 'ack'])
    assert.deepEqual(readClaims(dshHome), [])
  })
})

test('lite 模式默认不领活（三动作面板：领活由人点复制后在外面做）', async () => {
  await withHost({}, async ({ inbox }) => {
    await inbox.startWatcher()
    inbox.touch()
    await inbox.tick(true)
  })
  // 没有配置 lite=false 时，withHost 默认传入 lite:false（见上），这里单独断言默认值
  const { normalizeConfig } = await import('../index.js')
  assert.equal(normalizeConfig({}).lite, true)
})

test('没人看面板时不领活；面板一被访问就领（presence 闸钉死）', async () => {
  await withHost({}, async ({ inbox, logPath }) => {
    await new Promise(resolve => setTimeout(resolve, 150))     // 等启动那一拍跑完
    writeFileSync(logPath, '')
    inbox.runtime.lastClientAt = 0                              // 没人看
    await inbox.tick(false)
    assert.doesNotMatch(readFileSync(logPath, 'utf8'), /events claim/)
    assert.deepEqual(inbox.state.claims, [])
    inbox.touch()                                               // 面板发了一次请求
    await inbox.tick(false)
    assert.match(readFileSync(logPath, 'utf8'), /events claim/)
    assert.equal(inbox.state.claims.length, 1)
  }, { seedClaim: false, reserveLimit: 2, lite: false, sessionWork: true })
})

test('没人看面板时保活照样跑（关了标签页也不能让长活被判停滞）', async () => {
  const staleStart = Date.now() - 700_000                       // 早就过了 keepAlive 窗口
  await withHost({}, async ({ inbox, logPath }) => {
    await new Promise(resolve => setTimeout(resolve, 150))
    writeFileSync(logPath, '')
    inbox.runtime.lastClientAt = 0                               // 没人看
    inbox.runtime.keepAliveAt.clear()                            // 让保活到点
    await inbox.tick(false)
    assert.match(readFileSync(logPath, 'utf8'), /task note/)
  }, { workingStartedAt: staleStart })
})

test('任务已经不在 running（state-refused）：不再重试，ack 掉并说清账本已收口', async () => {
  await withHost({ FAKE_FINISH: 'refused' }, async ({ routes, logPath, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, true)
    assert.equal(payload.finished, false)
    assert.equal(payload.finishTerminal, true)
    assert.equal(payload.finishError, 'state-refused')
    assert.deepEqual(callOrder(logPath), ['say', 'finish', 'ack'])
    assert.deepEqual(readClaims(dshHome), [])
  })
})

test('老 bridge 没有 task finish：交付照走 ack，但标记 finishUnsupported', async () => {
  await withHost({ FAKE_FINISH: 'missing' }, async ({ routes, logPath, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, true)
    assert.equal(payload.finished, false)
    assert.equal(payload.finishUnsupported, true)
    assert.deepEqual(callOrder(logPath), ['say', 'finish', 'ack'])
    assert.deepEqual(readClaims(dshHome), [])
  })
})

test('默认不占会话：开工请求被明确拒绝（零污染）', async () => {
  await withHost({}, async ({ inbox }) => {
    const started = await inbox.start(42, 'session-x')
    assert.equal(started.ok, false)
    assert.equal(started.error, 'session-work-disabled')
  })
})

test('DSH 升级后能力缺失时：给明确错误，不抛异常（失败关闭但可读）', async () => {
  await withHost({}, async ({ inbox }) => {
    const started = await inbox.start(42, 'session-x')
    assert.equal(started.ok, false)
    assert.equal(started.error, 'prompt-unavailable')   // sessionWork=true 但没有 sessionController 服务
    const drafted = await inbox.draft({ eventId: 42 })
    assert.equal(drafted.ok, false)
    assert.equal(drafted.error, 'no-session')
    const released = await inbox.release(999, 'x')
    assert.equal(released.ok, false)
    assert.equal(released.error, 'not-held')
    const finished = await inbox.finishTask('', 'note')
    assert.equal(finished.ok, false)
    assert.equal(finished.error, 'no-task')
  }, { sessionWork: true })
})

test('lite 面板不注册、不心跳（否则 worker 会白让路 120s）', async () => {
  await withHost({}, async ({ inbox, logPath }) => {
    await new Promise(resolve => setTimeout(resolve, 150))
    writeFileSync(logPath, '')
    inbox.touch()
    await inbox.tick(false)
    assert.doesNotMatch(readFileSync(logPath, 'utf8'), /events register/)
    assert.equal(inbox.runtime.registered, false)
  }, { lite: true, seedClaim: false, reserveLimit: 0 })
})

test('老 bridge 不认识 --keep-event：自动退回不带该参数的 finish，再 ack', async () => {
  await withHost({ FAKE_NO_KEEP: '1' }, async ({ routes, logPath, dshHome }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({ body: JSON.stringify({ eventId: 42, body: '干完了' }) }), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, true)
    assert.equal(payload.finished, true)
    assert.equal(payload.acknowledged, true)
    assert.deepEqual(callOrder(logPath), ['say', 'finish', 'finish', 'ack'])
    const finishLines = readFileSync(logPath, 'utf8').split('\n').filter(line => /task finish/.test(line))
    assert.match(finishLines[0], /--keep-event/)
    assert.doesNotMatch(finishLines[1], /--keep-event/)
    assert.deepEqual(readClaims(dshHome), [])
  })
})
