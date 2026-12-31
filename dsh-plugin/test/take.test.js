import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, chmodSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createServer } from 'node:http'
import { panelProjection } from '../index.js'

test('本机工作台统一受理审批和接手，插件不能指定地址、代发或透传会话', async t => {
  const home = mkdtempSync(join(tmpdir(), 'desk-panel-'))
  const secret = 'a'.repeat(48)
  const calls = []
  const srv = createServer(async (req, res) => {
    let raw = ''
    for await (const chunk of req) raw += chunk
    const data = JSON.parse(raw)
    assert.equal(req.url, '/api')
    assert.equal(req.headers.authorization, 'Bearer ' + secret)
    assert.equal(req.headers.origin, 'http://127.0.0.1:' + srv.address().port)
    calls.push(data)
    res.end(JSON.stringify({ ok: true, message: '已受理', approvals: [], tasks: [], counts: {},
      private: secret }))
  })
  t.after(() => { srv.close(); rmSync(home, { recursive: true, force: true }) })
  await new Promise(resolve => srv.listen(0, '127.0.0.1', resolve))
  const file = join(home, 'workspace.html')
  assert.equal((await panelProjection(home)).ok, false)
  writeFileSync(file, '<a href="http://127.0.0.1:' + srv.address().port + '/#' + secret + '">', {mode: 0o600})
  const view = await panelProjection(home)
  assert.equal(view.ok, true)
  assert(!JSON.stringify(view).includes(secret))
  const revision = 'b'.repeat(24)
  const request = { taskId: 'T2', revision, action: 'take', text: '不透传' }
  assert.equal((await panelProjection(home, request)).ok, true)
  for (const bad of [{ action:'send' }, { taskId: 'T-1' }, { revision:'old' }]) {
    assert.equal((await panelProjection(home, { ...request, ...bad })).ok, false)
  }
  if (process.platform !== 'win32') {
    chmodSync(file, 0o644)
    assert.equal((await panelProjection(home)).ok, false)
  }
  assert.deepEqual(calls, [{ action:'panel' },{ action:'panel', decision:'take', taskId:'T2', revision }])
})
