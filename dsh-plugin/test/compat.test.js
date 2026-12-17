import test from 'node:test'
import assert from 'node:assert/strict'

import { createHostCompat, HOST_SERVICES } from '../compat.js'

function fakeCtx(services) {
  return { get: (name) => services[name] }
}

test('没有宿主能力时全部返回 unsupported，而不是抛错', async () => {
  const host = createHostCompat(fakeCtx({}))
  assert.deepEqual(host.capabilities(), {
    prompt: false, state: false, wait: false, workingDirectory: false, workspaceRegistry: false,
  })
  assert.deepEqual(await host.prompt({ sessionId: 's', requestId: 'r', text: 't' }),
    { ok: false, unsupported: true })
  assert.deepEqual(await host.ensureWorkspace({ path: '/x', name: 'x' }),
    { ok: false, unsupported: true })
  assert.equal(await host.setCwd({}, '/x'), false)
  assert.equal(host.getCwd({}), null)
  assert.equal(await host.resolveAgent('s'), undefined)
})

test('有 sessionController 时 prompt 参数形状正确', async () => {
  const calls = []
  const ctx = fakeCtx({
    sessionController: {
      prompt: async (payload) => { calls.push(payload) },
      state: async () => ({ cursor: 7 }),
      wait: async () => ({ messages: [] }),
    },
  })
  const host = createHostCompat(ctx)
  assert.equal(host.canPrompt, true)
  assert.deepEqual(await host.prompt({ sessionId: 'sess-1', requestId: 'req-1', text: '干活' }),
    { ok: true })
  assert.equal(calls.length, 1)
  assert.equal(calls[0].sessionId, 'sess-1')
  assert.equal(calls[0].mode, 'queue')
  assert.deepEqual(calls[0].content, [{ type: 'text', text: '干活' }])
  assert.deepEqual(await host.state('sess-1'), { cursor: 7 })
})

test('prompt 抛错时返回可读原因，不抛出', async () => {
  const ctx = fakeCtx({
    sessionController: { prompt: async () => { throw new Error('boom') } },
  })
  const host = createHostCompat(ctx)
  assert.deepEqual(await host.prompt({ sessionId: 's', requestId: 'r', text: 't' }),
    { ok: false, error: 'boom' })
})

test('工作目录可读可设', async () => {
  let current = '/old'
  const ctx = fakeCtx({
    workingDirectory: {
      get: () => current,
      set: async (_agent, dir) => { current = dir },
    },
  })
  const host = createHostCompat(ctx)
  assert.equal(host.getCwd({}), '/old')
  assert.equal(await host.setCwd({}, '/new'), true)
  assert.equal(host.getCwd({}), '/new')
})

test('ensureWorkspace 用文档签名 create(path, title) —— 只传位置参数', async () => {
  const calls = []
  const ctx = fakeCtx({
    workspaceRegistry: {
      create: async (...args) => {
        calls.push(args)
        // 真实 DSH 返回 { id, record }，这里照抄该形状
        return { id: 'w2', record: { path: args[0], title: args[1] || 'default' } }
      },
    },
  })
  const host = createHostCompat(ctx)
  const created = await host.ensureWorkspace({ path: '/new', name: 'feishu-bridge-worker' })
  assert.equal(created.ok, true)
  assert.equal(created.reused, false)
  assert.equal(calls.length, 1)
  assert.equal(calls[0][0], '/new')                       // path 是字符串
  assert.equal(calls[0][1], 'feishu-bridge-worker')       // title 是字符串
  assert.equal(typeof calls[0][1], 'string')
  assert.equal(typeof calls[0][0], 'string')
})

test('ensureWorkspace 复用已有工作区（list 里找到同 path）', async () => {
  let creates = 0
  const ctx = fakeCtx({
    workspaceRegistry: {
      list: () => [{ id: 'w1', record: { path: '/work', title: 'work' } }],
      create: async () => { creates += 1; return {} },
    },
  })
  const host = createHostCompat(ctx)
  const reused = await host.ensureWorkspace({ path: '/work', name: 'work' })
  assert.equal(reused.ok, true)
  assert.equal(reused.reused, true)
  assert.equal(creates, 0)
})

test('create 返回形状不对时放弃，不换签名再猜（事故回归）', async () => {
  const calls = []
  const ctx = fakeCtx({
    workspaceRegistry: {
      create: async (...args) => { calls.push(args); return { id: 'x', record: { title: { name: 'bad' } } } },
    },
  })
  const host = createHostCompat(ctx)
  const result = await host.ensureWorkspace({ path: '/new', name: 'w' })
  assert.equal(result.ok, false)
  assert.match(String(result.error), /形状不对/)
  assert.equal(calls.length, 1)   // 只调用一次，不许试第二种签名
})

test('ensureWorkspace 传给 create 的 title 必须是字符串（对象 title 会写坏 workspace.json 并崩掉侧栏）', async () => {
  const calls = []
  const ctx = fakeCtx({
    workspaceRegistry: {
      list: () => [],
      create: async (...args) => { calls.push(args); return { id: 'w1', path: args[0] } },
    },
  })
  const host = createHostCompat(ctx)
  await host.ensureWorkspace({ path: '/new', name: 'feishu-bridge-worker' })
  assert.equal(calls.length, 1)
  const [path, title] = calls[0]
  assert.equal(path, '/new')
  assert.equal(typeof title, 'string')
  assert.equal(title, 'feishu-bridge-worker')
  // 没给 name 时也不能退化成对象 title
  await host.ensureWorkspace({ path: '/new-2' })
  assert.equal(calls[1][0], '/new-2')
  assert.equal(calls[1][1] === undefined || typeof calls[1][1] === 'string', true)
})

test('服务名清单集中在这一个文件里', () => {
  assert.deepEqual(HOST_SERVICES, [
    'sessionController', 'workingDirectory', 'agents', 'sessions', 'workspaceRegistry',
  ])
})
