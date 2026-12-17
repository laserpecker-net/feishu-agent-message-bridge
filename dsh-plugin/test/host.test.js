import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { apply } from '../index.js'

function fakeCtx(options = {}) {
  const effects = []
  const routes = new Map()
  const ctx = {
    effect(fn, label) {
      if (options.effectThrows) throw new Error('no effect service')
      const disposer = fn()
      effects.push({ label, disposer })
      return disposer
    },
    webServer: {
      register({ path, handler }) {
        routes.set(path, handler)
        return () => routes.delete(path)
      },
    },
    connection: { requestRejection: () => undefined },
    get: () => undefined,
  }
  return { ctx, routes, effects }
}

function fakeReq({ method = 'GET', headers = {}, body = '' } = {}) {
  const listeners = new Map()
  const req = {
    method,
    headers,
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
    if (body) for (const cb of listeners.get('data') || []) cb(Buffer.from(body))
    for (const cb of listeners.get('end') || []) cb()
  })
  return req
}

function fakeRes() {
  const res = {
    statusCode: 200,
    headers: {},
    body: '',
    finished: false,
    setHeader(name, value) { res.headers[String(name).toLowerCase()] = String(value) },
    end(chunk) {
      res.finished = true
      if (chunk !== undefined) res.body = String(chunk)
    },
  }
  return res
}

async function withHost(fn) {
  const home = mkdtempSync(join(tmpdir(), 'bridge-home-'))
  const dshHome = mkdtempSync(join(tmpdir(), 'dsh-home-'))
  mkdirSync(join(dshHome, 'feishu-bridge'), { recursive: true })
  process.env.DSH_HOME = dshHome
  let previous = process.env.FEISHU_BRIDGE_HOME
  process.env.FEISHU_BRIDGE_HOME = home
  const { ctx, routes, effects } = fakeCtx()
  const inbox = apply(ctx, {
    bridgeHome: home,
    bridgeCommand: ['/bin/false'], // 绝不碰真 bridge
    pollMs: 60_000,
    reserveLimit: 0,
  })
  try {
    await fn({ inbox, routes, home })
  } finally {
    for (const { disposer } of effects.reverse()) {
      try { if (typeof disposer === 'function') disposer() } catch { /* ignore */ }
    }
    if (previous === undefined) delete process.env.FEISHU_BRIDGE_HOME
    else process.env.FEISHU_BRIDGE_HOME = previous
    delete process.env.DSH_HOME
  }
}

test('注册 8 条同源路由（refresh 死路由已删；2026-12-09 加 decline；2026-12-16 加 take）', async () => {
  await withHost(async ({ routes }) => {
    assert.deepEqual([...routes.keys()].sort(), [
      '/feishu-bridge/approve', '/feishu-bridge/decline', '/feishu-bridge/draft',
      '/feishu-bridge/release', '/feishu-bridge/report', '/feishu-bridge/start',
      '/feishu-bridge/status', '/feishu-bridge/take',
    ])
  })
})

test('lite 模式默认开：状态里能看到 settings.lite，且不领活', async () => {
  await withHost(async ({ routes, inbox }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/status')(fakeReq(), res)
    const payload = JSON.parse(res.body)
    assert.equal(payload.settings.lite, true)
    inbox.touch()
    await inbox.tick(false)
    assert.deepEqual(inbox.state.claims, [])
  })
})

test('接手缺 eventId 时返回 400（不调 CLI）', async () => {
  await withHost(async ({ routes }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/take')(fakeReq({ method: 'POST', body: '{}' }), res)
    assert.equal(res.statusCode, 400)
    assert.equal(JSON.parse(res.body).ok, false)
  })
})

test('拒绝执行缺 taskId 时返回 400（不调 CLI）', async () => {
  await withHost(async ({ routes }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/decline')(fakeReq({ method: 'POST', body: '{}' }), res)
    assert.equal(res.statusCode, 400)
    assert.equal(JSON.parse(res.body).ok, false)
  })
})

test('GET /status：db 缺失时也返回结构化状态，不抛', async () => {
  await withHost(async ({ routes }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/status')(fakeReq(), res)
    assert.equal(res.statusCode, 200)
    const payload = JSON.parse(res.body)
    assert.equal(payload.ok, true)
    assert.equal(payload.bridge.ok, false)
    assert.equal(payload.bridge.reason, 'db-missing')
    assert.equal(payload.health.registered, false)
    assert.ok(payload.health.lastError === null || typeof payload.health.lastError === 'string')
    assert.equal(payload.settings.keepAliveSeconds, 600)
    assert.equal(payload.settings.autoDeliver, undefined)
    assert.equal(Array.isArray(payload.tasks), true)
    assert.deepEqual(payload.approvals, [], '没有库时待批卡是空数组，不是 undefined')
    assert.equal(payload.counts.pendingApproval, 0)
    assert.equal(payload.orphanLeases, 0)
  })
})

test('启动时没有客户端在线：不注册成 panel、不领活', async () => {
  await withHost(async ({ inbox }) => {
    await new Promise(resolve => setTimeout(resolve, 150))
    assert.equal(inbox.runtime.registered, false)
    assert.deepEqual(inbox.state.claims, [])
    assert.ok(inbox.runtime.lastTickAt > 0)
  })
})

test('方法/媒体类型/请求体三道门给出正确的状态码', async () => {
  await withHost(async ({ routes }) => {
    const statusHandler = routes.get('/feishu-bridge/status')
    const releaseHandler = routes.get('/feishu-bridge/release')

    const wrongMethod = fakeRes()
    await statusHandler(fakeReq({ method: 'POST' }), wrongMethod)
    assert.equal(wrongMethod.statusCode, 405)
    assert.equal(wrongMethod.headers.allow, 'GET, HEAD')

    const wrongType = fakeRes()
    await releaseHandler(fakeReq({ method: 'POST', headers: { 'content-type': 'text/plain' }, body: '{}' }), wrongType)
    assert.equal(wrongType.statusCode, 415)

    const badJson = fakeRes()
    await releaseHandler(fakeReq({ method: 'POST', headers: { 'content-type': 'application/json' }, body: '{' }), badJson)
    assert.equal(badJson.statusCode, 400)
    assert.match(JSON.parse(badJson.body).error, /invalid json/)

    const missingField = fakeRes()
    await releaseHandler(fakeReq({ method: 'POST', headers: { 'content-type': 'application/json' }, body: '{}' }), missingField)
    assert.equal(missingField.statusCode, 400)
    assert.match(JSON.parse(missingField.body).error, /eventId required/)

    const notHeld = fakeRes()
    await releaseHandler(fakeReq({
      method: 'POST', headers: { 'content-type': 'application/json' }, body: '{"eventId":1}',
    }), notHeld)
    assert.equal(notHeld.statusCode, 200)
    assert.equal(JSON.parse(notHeld.body).ok, false)
    assert.equal(JSON.parse(notHeld.body).error, 'not-held')
  })
})

test('超过 64KiB 的请求体回 413（不是误导性的 400）', async () => {
  await withHost(async ({ routes }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/report')(fakeReq({
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: '{"eventId":1,"body":"' + 'x'.repeat(70 * 1024) + '"}',
    }), res)
    assert.equal(res.statusCode, 413)
  })
})

test('Host 半初始化失败不炸宿主（缺 webServer 也不抛）', async () => {
  const dshHome = mkdtempSync(join(tmpdir(), 'dsh-home-'))
  process.env.DSH_HOME = dshHome
  const { ctx } = fakeCtx({ effectThrows: true })
  assert.doesNotThrow(() => apply(ctx, { bridgeHome: dshHome, bridgeCommand: ['/bin/false'] }))
  delete process.env.DSH_HOME
})

/**
 * 假 bridge：把 argv/stdin 记到文件里，再回一段预设 JSON（绝不碰真 bridge）。
 *
 * 用**落盘的脚本文件**而不是 `node -e`：插件会把 `--home <dir>` 拼在命令后面，
 * 而 `node -e code --home …` 会把 `--home` 当成 node 自己的选项直接报错（bad option）。
 */
function fakeBridgeCommand(recordPath, payload) {
  const scriptPath = recordPath.replace(/\.json$/, '') + '-fake-bridge.cjs'
  const script = [
    "const fs = require('node:fs');",
    'const argv = process.argv.slice(2);',
    "let stdin = '';",
    'try { stdin = fs.readFileSync(0, "utf8") } catch {}',
    'fs.appendFileSync(' + JSON.stringify(recordPath) + ', JSON.stringify({ argv, stdin }) + "\\n");',
    'process.stdout.write(' + JSON.stringify(JSON.stringify(payload)) + ');',
  ].join('\n')
  writeFileSync(scriptPath, script, { mode: 0o700 })
  return [process.execPath, scriptPath]
}

/** 假 bridge 的调用流水（插件自己还会发心跳/注册，所以按需过滤，不假设"最后一次就是我这次"）。 */
function bridgeCalls(recordPath, needle) {
  return readFileSync(recordPath, 'utf8')
    .split('\n')
    .filter(Boolean)
    .map(line => JSON.parse(line))
    .filter(call => !needle || call.argv.includes(needle))
}

async function withFakeBridge(payload, fn) {
  const home = mkdtempSync(join(tmpdir(), 'bridge-home-'))
  const dshHome = mkdtempSync(join(tmpdir(), 'dsh-home-'))
  const recordPath = join(home, 'record.json')
  mkdirSync(join(dshHome, 'feishu-bridge'), { recursive: true })
  process.env.DSH_HOME = dshHome
  const previous = process.env.FEISHU_BRIDGE_HOME
  process.env.FEISHU_BRIDGE_HOME = home
  const { ctx, routes, effects } = fakeCtx()
  const inbox = apply(ctx, {
    bridgeHome: home,
    bridgeCommand: fakeBridgeCommand(recordPath, payload),
    pollMs: 60_000,
    reserveLimit: 0,
  })
  try {
    await fn({ inbox, routes, home, recordPath })
  } finally {
    for (const { disposer } of effects.reverse()) {
      try { if (typeof disposer === 'function') disposer() } catch { /* ignore */ }
    }
    if (previous === undefined) delete process.env.FEISHU_BRIDGE_HOME
    else process.env.FEISHU_BRIDGE_HOME = previous
    delete process.env.DSH_HOME
  }
}

function approveReq(body) {
  return fakeReq({
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
}

test('POST /approve：请求形状不对时 400，且一次 CLI 都不起', async () => {
  await withHost(async ({ routes }) => {
    const handler = routes.get('/feishu-bridge/approve')

    const noTask = fakeRes()
    await handler(approveReq({ decision: 'approve' }), noTask)
    assert.equal(noTask.statusCode, 400)
    assert.match(JSON.parse(noTask.body).error, /taskId/)

    const badTask = fakeRes()
    await handler(approveReq({ taskId: 'om_not_a_task', decision: 'approve' }), badTask)
    assert.equal(badTask.statusCode, 400)

    const badDecision = fakeRes()
    await handler(approveReq({ taskId: 'tsk_abc123', decision: 'maybe' }), badDecision)
    assert.equal(badDecision.statusCode, 400)
    assert.match(JSON.parse(badDecision.body).error, /decision/)
  })
})

test('POST /approve：批准走 `task approve --kind panel`，拒绝走 `task reject`', async () => {
  const payload = { ok: true, applied: true, duplicate: false, task: { id: 'tsk_abc123' } }
  await withFakeBridge(payload, async ({ routes, recordPath }) => {
    const handler = routes.get('/feishu-bridge/approve')

    const approved = fakeRes()
    await handler(approveReq({ taskId: 'tsk_abc123', decision: 'approve' }), approved)
    assert.equal(approved.statusCode, 200)
    assert.equal(JSON.parse(approved.body).ok, true)
    const [first] = bridgeCalls(recordPath, 'task')
    assert.deepEqual(first.argv.slice(0, 6), [
      '--home', first.argv[1], 'task', 'approve', 'tsk_abc123', '--mid',
    ])
    assert.match(first.argv.join(' '), /--kind panel/)
    assert.doesNotMatch(first.argv.join(' '), /--executor/,
      'lite 只是批准、不执行；executor 必须留给真正领取的人（2026-12-17 审计）')
    assert.match(first.argv.join(' '), /--body-file -/)
    assert.match(first.argv.join(' '), /--mid panel:dsh-panel:/)

    const rejected = fakeRes()
    await handler(approveReq({ taskId: 'tsk_abc123', decision: 'reject' }), rejected)
    const calls = bridgeCalls(recordPath, 'task')
    const second = calls[calls.length - 1]
    assert.match(second.argv.join(' '), /task reject tsk_abc123/)
    assert.doesNotMatch(second.argv.join(' '), /--kind panel/, '拒绝不需要批准档')
    assert.doesNotMatch(second.argv.join(' '), /--body-file/,
      'task reject 没有正文参数，多传一个会被 argparse 拒掉（真机 2026-12-07 踩到）')
  })
})

test('POST /approve：老 bridge 不给 `--kind` 时回 old-bridge，让人去飞书批', async () => {
  await withHost(async ({ routes }) => {
    // /bin/false：非零退出 + 没有 JSON → CLI 失败分支；文案由插件给，不是白屏。
    const res = fakeRes()
    await routes.get('/feishu-bridge/approve')(approveReq({ taskId: 'tsk_abc123', decision: 'approve' }), res)
    assert.equal(res.statusCode, 200)
    const body = JSON.parse(res.body)
    assert.equal(body.ok, false)
    assert.equal(body.error, 'cli-failed')
    assert.ok(String(body.message || '').length > 0, '失败要说一句人话，不能只有 error 码')
  })
})

test('POST /approve：账本说"这张卡已经不在待批"时不假装成功', async () => {
  const payload = { ok: false, applied: false, duplicate: false, task: { id: 'tsk_abc123' } }
  await withFakeBridge(payload, async ({ routes }) => {
    const res = fakeRes()
    await routes.get('/feishu-bridge/approve')(approveReq({ taskId: 'tsk_abc123', decision: 'approve' }), res)
    const body = JSON.parse(res.body)
    assert.equal(body.ok, false)
    assert.equal(body.error, 'not-pending')
    assert.match(body.message, /不在待批/)
  })
})
