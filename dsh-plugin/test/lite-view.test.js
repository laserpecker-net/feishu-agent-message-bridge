import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const source = readFileSync(new URL('../client.js', import.meta.url), 'utf8')

function sameDeps(left, right) {
  if (!left || !right || left.length !== right.length) return false
  return left.every((item, index) => Object.is(item, right[index]))
}

function createRuntime() {
  const stores = new Map()
  let current = null
  let tree = null
  let root = null
  let rendering = false
  let needsRender = false
  let pendingEffects = []

  const storeFor = type => {
    let store = stores.get(type)
    if (!store) {
      store = {
        cursor: 0,
        values: new Map(),
        memos: new Map(),
        effects: new Map(),
      }
      stores.set(type, store)
    }
    return store
  }

  const schedule = () => {
    if (rendering) {
      needsRender = true
      return
    }
    render()
  }

  const api = {
    createElement(type, props, ...children) {
      return { type, props: { ...(props || {}), children } }
    },
    useState(initial) {
      const store = current
      const index = store.cursor++
      if (!store.values.has(index)) {
        store.values.set(index, typeof initial === 'function' ? initial() : initial)
      }
      const set = next => {
        const value = typeof next === 'function' ? next(store.values.get(index)) : next
        if (Object.is(value, store.values.get(index))) return
        store.values.set(index, value)
        schedule()
      }
      return [store.values.get(index), set]
    },
    useCallback(fn, deps) {
      const store = current
      const index = store.cursor++
      const previous = store.memos.get(index)
      if (previous && sameDeps(previous.deps, deps)) return previous.fn
      store.memos.set(index, { fn, deps })
      return fn
    },
    useEffect(fn, deps) {
      const store = current
      const index = store.cursor++
      const previous = store.effects.get(index)
      if (!previous || !sameDeps(previous.deps, deps)) {
        pendingEffects.push({ store, index, fn, deps })
      }
    },
  }

  const renderNode = node => {
    if (node === null || node === undefined || typeof node === 'boolean') return null
    if (Array.isArray(node)) {
      return node.flatMap(child => {
        const rendered = renderNode(child)
        if (rendered === null) return []
        return Array.isArray(rendered) ? rendered : [rendered]
      })
    }
    if (typeof node === 'string' || typeof node === 'number') return String(node)
    if (typeof node.type === 'function') {
      const store = storeFor(node.type)
      const previous = current
      current = store
      store.cursor = 0
      let output
      try {
        output = node.type(node.props || {})
      } finally {
        current = previous
      }
      return renderNode(output)
    }
    if (typeof node.type === 'string') {
      const raw = node.props && node.props.children !== undefined ? node.props.children : []
      const list = Array.isArray(raw) ? raw : [raw]
      const children = []
      for (const child of list) {
        const rendered = renderNode(child)
        if (rendered === null) continue
        if (Array.isArray(rendered)) children.push(...rendered)
        else children.push(rendered)
      }
      return { type: node.type, props: node.props || {}, children }
    }
    throw new Error('无法渲染的节点：' + String(node && node.type))
  }

  const render = () => {
    if (!root) return
    rendering = true
    needsRender = false
    pendingEffects = []
    current = null
    tree = renderNode(root)
    rendering = false
    const effects = pendingEffects
    pendingEffects = []
    for (const effect of effects) {
      const previous = effect.store.effects.get(effect.index)
      if (previous && previous.cleanup) previous.cleanup()
      const cleanup = effect.fn()
      effect.store.effects.set(effect.index, { deps: effect.deps, cleanup })
    }
    if (needsRender) render()
  }

  const textOf = node => {
    if (node === null || node === undefined || typeof node === 'boolean') return ''
    if (typeof node === 'string') return node
    if (Array.isArray(node)) return node.map(textOf).join(' ')
    return (node.children || []).map(textOf).join(' ')
  }

  const nodesOf = () => {
    const out = []
    const visit = node => {
      if (!node || typeof node !== 'object') return
      if (Array.isArray(node)) {
        for (const child of node) visit(child)
        return
      }
      out.push(node)
      for (const child of node.children || []) visit(child)
    }
    visit(tree)
    return out
  }

  const button = label => {
    const found = nodesOf().find(node => node.type === 'button' && textOf(node).trim() === label)
    assert.ok(found, '找不到按钮：' + label + '\n当前文字：' + textOf(tree))
    return found
  }

  return {
    api,
    mount(Component, props) {
      root = { type: Component, props: props || {} }
      render()
    },
    text() {
      return textOf(tree)
    },
    buttons() {
      return nodesOf()
        .filter(node => node.type === 'button')
        .map(node => textOf(node).trim())
    },
    has(text) {
      return textOf(tree).includes(text)
    },
    click(label) {
      button(label).props.onClick({})
    },
    async flush(rounds = 16) {
      for (let index = 0; index < rounds; index += 1) await Promise.resolve()
    },
  }
}

function response(payload) {
  return {
    ok: true,
    status: 200,
    async json() {
      return payload
    },
  }
}

function makeHarness(data, options = {}) {
  const calls = []
  let clipboard = ''
  const runtime = createRuntime()

  const fetchImpl = async (url, init = {}) => {
    const request = {
      url: String(url),
      method: init.method || 'GET',
      headers: init.headers || {},
      body: init.body || null,
    }
    calls.push(request)
    if (request.method === 'GET') {
      if (options.statusError) throw options.statusError
      return response(typeof data === 'function' ? data() : data)
    }
    if (request.url.endsWith('/feishu-bridge/decision')) {
      const payload = typeof options.decision === 'function'
        ? options.decision(JSON.parse(request.body))
        : (options.decision || { ok: true })
      return response(payload)
    }
    throw new Error('意外的请求：' + request.url)
  }

  const document = {
    baseURI: 'http://localhost/',
    visibilityState: 'visible',
    body: { appendChild() {}, removeChild() {} },
    createElement() {
      return { value: '', style: {}, select() {} }
    },
    execCommand() {
      return false
    },
  }

  const window = {
    __ModuleLoader__: {
      load(definition) {
        window.definition = definition
      },
    },
    setTimeout() { return 1 },
    clearTimeout() {},
  }

  let loaded = null
  const sandbox = {
    console,
    URL,
    document,
    navigator: {
      clipboard: {
        async writeText(text) { clipboard = text },
      },
    },
    window,
    fetch: fetchImpl,
  }

  vm.runInNewContext(source, sandbox, { filename: 'client.js' })
  loaded = window.definition
  assert.ok(loaded, 'client.js 没有通过 __ModuleLoader__ 注册')

  const mod = loaded.factory(name => {
    if (name === 'react') return runtime.api
    throw new Error('意外的依赖：' + name)
  })

  let registration = null
  mod.apply({
    slots: {
      inject(name, callback) {
        assert.equal(name, 'conversation.input.dock')
        return callback()
      },
      register(config, component) {
        registration = { config, component }
        return config
      },
    },
  })
  assert.ok(registration, '面板没有注册到槽位')

  runtime.mount(registration.component, { sessionId: 'session-1' })
  return { runtime, mod, registration, calls, clipboard: () => clipboard }
}

async function mountLite(data, options) {
  const harness = makeHarness(data, options)
  await harness.runtime.flush()
  return harness
}

function liteData(overrides = {}) {
  return {
    pluginVersion: '0.5.0',
    settings: { lite: true },
    bridge: { ok: true, schema: 13 },
    worker: { online: true },
    health: { ok: true },
    counts: { pending: 0, held: 0, pendingApproval: 0, attention: 0, elsewhere: 0 },
    approvals: [],
    tasks: [],
    ...overrides,
  }
}

test('精简 GET 只按约定字段分区展示，异常不透出正文和来源', async () => {
  const harness = await mountLite(liteData({
    counts: { pending: 1, held: 1, pendingApproval: 1, attention: 2, elsewhere: 0 },
    approvals: [{
      taskId: 'approval-1',
      cardNo: '101',
      title: '批准我',
      revision: 3,
      waitingSeconds: 90,
    }],
    tasks: [
      {
        taskId: 'task-1',
        eventId: 'event-1',
        cardNo: '102',
        title: '待接手任务',
        revision: 1,
        phase: 'pending',
        waitingSeconds: 30,
      },
      {
        taskId: 'task-2',
        eventId: 'event-2',
        cardNo: '103',
        title: '已接手任务',
        revision: 2,
        phase: 'taken',
        waitingSeconds: 120,
      },
    ],
    attention: {
      rows: [{ ref: 'x', preview: '敏感正文', chatId: 'oc_secret', chatName: '秘密群' }],
      total: 2,
    },
    chatId: 'oc_secret',
    requirement: '原文机密',
  }))

  assert.equal(harness.calls.length, 1)
  assert.equal(harness.calls[0].method, 'GET')
  assert.equal(harness.calls[0].url, 'http://localhost/feishu-bridge/status')

  const text = harness.runtime.text()
  assert.ok(text.includes('#101 批准我'))
  assert.ok(text.includes('#102 待接手任务'))
  assert.ok(text.includes('#103 已接手任务'))
  assert.ok(text.includes('待批（1）'))
  assert.ok(text.includes('待接手（1）'))
  assert.ok(text.includes('已接手待交付（1）'))
  assert.ok(text.includes('待核查异常（2）'))
  assert.ok(text.includes('请到工作台核对'))
  assert.ok(text.includes('去工作台继续跟进'))
  assert.ok(text.includes('后台执行端在线'))
  assert.ok(text.includes('v0.5.0'))

  assert.ok(!text.includes('敏感正文'))
  assert.ok(!text.includes('oc_secret'))
  assert.ok(!text.includes('秘密群'))
  assert.ok(!text.includes('原文机密'))
  assert.ok(!text.includes('来源会话'))
  assert.ok(!text.includes('自动跳过'))
  assert.ok(!text.includes('拒绝执行'))
  assert.ok(!text.includes('不予处理'))
  assert.ok(!text.includes('复制任务信息'))
  assert.ok(!text.includes('feishu-bridge/take'))

  assert.deepEqual(harness.runtime.buttons(), [
    '收起',
    '批准派发',
    '不批准',
    '我来接手',
    '复制摘要',
    '复制摘要',
  ])
})

test('审批和接手统一 POST decision，显示结果并刷新', async () => {
  const base = liteData({
    counts: { pending: 1, held: 0, pendingApproval: 1, attention: 0, elsewhere: 0 },
    approvals: [{
      taskId: 'approval-1',
      cardNo: '101',
      title: '批准我',
      revision: 3,
      waitingSeconds: 90,
    }],
    tasks: [{
      taskId: 'task-1',
      eventId: 'event-1',
      cardNo: '102',
      title: '待接手任务',
      revision: 1,
      phase: 'pending',
      waitingSeconds: 30,
    }],
  })
  const harness = await mountLite(base)

  harness.runtime.click('批准派发')
  await harness.runtime.flush()
  let posts = harness.calls.filter(call => call.method === 'POST')
  assert.equal(posts.length, 1)
  assert.equal(posts[0].url, 'http://localhost/feishu-bridge/decision')
  assert.equal(posts[0].headers['content-type'], 'application/json')
  assert.deepEqual(JSON.parse(posts[0].body), {
    taskId: 'approval-1',
    revision: 3,
    action: 'approve',
  })
  assert.ok(harness.runtime.has('已批准派发'))
  assert.ok(harness.calls.filter(call => call.method === 'GET').length >= 2)

  harness.runtime.click('不批准')
  await harness.runtime.flush()
  posts = harness.calls.filter(call => call.method === 'POST')
  assert.deepEqual(JSON.parse(posts[posts.length - 1].body), {
    taskId: 'approval-1',
    revision: 3,
    action: 'reject',
  })
  assert.ok(harness.runtime.has('已不批准'))

  harness.runtime.click('我来接手')
  await harness.runtime.flush()
  posts = harness.calls.filter(call => call.method === 'POST')
  assert.deepEqual(JSON.parse(posts[posts.length - 1].body), {
    taskId: 'task-1',
    revision: 1,
    action: 'take',
  })
  assert.ok(harness.runtime.has('已接手，去工作台继续跟进'))
  assert.ok(harness.calls.every(call => /\/feishu-bridge\/(status|decision)$/.test(call.url)))
})

test('decision 返回 ok:false 时显示 message，仍然刷新', async () => {
  const harness = await mountLite(liteData({
    counts: { pending: 0, held: 0, pendingApproval: 1, attention: 0, elsewhere: 0 },
    approvals: [{
      taskId: 'approval-1',
      cardNo: '101',
      title: '批准我',
      revision: 3,
      waitingSeconds: 90,
    }],
  }), { decision: { ok: false, message: '版本已变化' } })

  harness.runtime.click('批准派发')
  await harness.runtime.flush()

  assert.ok(harness.runtime.has('操作失败：版本已变化'))
  assert.ok(!harness.runtime.has('已批准派发'))
  assert.ok(harness.calls.filter(call => call.method === 'GET').length >= 2)
})

test('复制摘要不带命令或原文，不发请求，也不隐藏行', async () => {
  const harness = await mountLite(liteData({
    counts: { pending: 1, held: 1, pendingApproval: 0, attention: 0, elsewhere: 0 },
    tasks: [
      {
        taskId: 'task-1',
        eventId: 'event-1',
        cardNo: '102',
        title: '待接手任务',
        revision: 1,
        phase: 'pending',
        waitingSeconds: 30,
        requirement: '原文机密',
        chatId: 'oc_secret',
      },
      {
        taskId: 'task-2',
        eventId: 'event-2',
        cardNo: '103',
        title: '已接手任务',
        revision: 2,
        phase: 'taken',
        waitingSeconds: 120,
      },
    ],
  }))

  const before = harness.calls.length
  harness.runtime.click('复制摘要')
  await harness.runtime.flush()

  assert.equal(harness.clipboard(), '#102 待接手任务\n未经授权，不得执行或对外转发。')
  assert.equal(harness.calls.length, before)
  assert.equal(harness.calls.filter(call => call.method === 'POST').length, 0)
  assert.ok(harness.runtime.has('#102 待接手任务'))
  assert.ok(harness.runtime.has('#103 已接手任务'))
  assert.ok(harness.runtime.has('摘要已复制'))

  const copied = harness.clipboard()
  assert.ok(!copied.includes('feishu-bridge'))
  assert.ok(!copied.includes('events claim'))
  assert.ok(!copied.includes('task finish'))
  assert.ok(!copied.includes('原文机密'))
  assert.ok(!copied.includes('oc_secret'))
})

test('列表超过 5 条可查看全部，收起后面板只留标题栏', async () => {
  const tasks = Array.from({ length: 7 }, (_, index) => ({
    taskId: 'task-' + String(index + 1),
    eventId: 'event-' + String(index + 1),
    cardNo: String(201 + index),
    title: '待接手 ' + String(index + 1),
    revision: 1,
    phase: 'pending',
    waitingSeconds: 10,
  }))
  const harness = await mountLite(liteData({
    counts: { pending: 7, held: 0, pendingApproval: 0, attention: 0, elsewhere: 0 },
    tasks,
  }))

  assert.ok(harness.runtime.has('#201 待接手 1'))
  assert.ok(harness.runtime.has('#205 待接手 5'))
  assert.ok(!harness.runtime.has('#206 待接手 6'))
  assert.ok(!harness.runtime.has('#207 待接手 7'))

  harness.runtime.click('查看全部（7）')
  await harness.runtime.flush()
  assert.ok(harness.runtime.has('#206 待接手 6'))
  assert.ok(harness.runtime.has('#207 待接手 7'))
  assert.ok(harness.runtime.buttons().includes('收起列表'))

  harness.runtime.click('收起')
  await harness.runtime.flush()
  assert.ok(!harness.runtime.has('#201 待接手 1'))
  assert.ok(harness.runtime.buttons().includes('展开'))

  harness.runtime.click('展开')
  await harness.runtime.flush()
  assert.ok(harness.runtime.has('#207 待接手 7'))
})

test('空列表显示已连接，并明确后台任务去看工作台', async () => {
  const harness = await mountLite(liteData())

  const text = harness.runtime.text()
  assert.ok(text.includes('飞书桥 · 已连接'))
  assert.ok(text.includes('无待批或待接手'))
  assert.ok(text.includes('后台任务请看工作台'))
  assert.ok(!text.includes('待办 0 条'))
  assert.equal(harness.calls.length, 1)
  assert.equal(harness.runtime.buttons().length, 0)
})

test('保留槽位注册、GET 路径和未连接时的原错误文案', async () => {
  const harness = makeHarness(liteData(), { statusError: 'bridge 连不上' })
  await harness.runtime.flush()

  assert.deepEqual([...harness.mod.inject], ['slots'])
  assert.equal(harness.registration.config.name, 'conversation.input.dock')
  assert.equal(harness.registration.config.id, 'feishu-bridge-inbox')
  assert.equal(harness.registration.config.order, 30)
  assert.equal(harness.calls[0].url, 'http://localhost/feishu-bridge/status')
  assert.ok(harness.runtime.has('飞书桥面板未连接：bridge 连不上'), harness.runtime.text())
  assert.ok(harness.runtime.has('不影响 DSH'))
})
