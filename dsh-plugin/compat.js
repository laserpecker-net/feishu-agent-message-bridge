/**
 * 唯一碰 DSH 宿主服务的文件（2026-12-08）。
 *
 * 为什么单独一个文件：面板对 DSH 的依赖只允许有这几处——会话注入、工作目录、Agent 查找、
 * 将来的工作区注册。把它们收在这里，DSH 升级时只需要改这一个文件；其它逻辑（账本、卡片、
 * 回填、状态机）都不 import DSH。
 *
 * 规矩：
 *   1. 只用**注入的服务名**，不 import DSH 内部模块、不读它的源码；
 *   2. 每个能力先探测再用：拿不到就返回 `{unsupported:true}`，不抛、不猜；
 *   3. 调用失败只回可读原因，不把异常抛到插件外层。
 */

/** 面板用到的宿主服务名（与 inject 声明保持同一口径）。 */
export const HOST_SERVICES = [
  'sessionController',
  'workingDirectory',
  'agents',
  'sessions',
  'workspaceRegistry',
]

/** 从 cordis ctx 里取服务；取不到/抛错都当没有。 */
export function resolveService(ctx, name) {
  try {
    if (ctx && typeof ctx.get === 'function') return ctx.get(name)
    return ctx ? Reflect.get(ctx, name) : undefined
  } catch {
    return undefined
  }
}

function messageOf(error) {
  if (!error) return 'unknown'
  const text = error.message || error.error || error
  return String(text).slice(0, 200)
}

/**
 * 建一个宿主适配器。`ctx` 只要有 `get(name)` 就行（真宿主是 cordis ctx，测试里是假的）。
 */
export function createHostCompat(ctx) {
  const sessionController = resolveService(ctx, 'sessionController')
  const workingDirectory = resolveService(ctx, 'workingDirectory')
  const agents = resolveService(ctx, 'agents')
  const sessions = resolveService(ctx, 'sessions')
  const workspaceRegistry = resolveService(ctx, 'workspaceRegistry')

  const canPrompt = !!(sessionController && typeof sessionController.prompt === 'function')
  const canState = !!(sessionController && typeof sessionController.state === 'function')
  const canWait = !!(sessionController && typeof sessionController.wait === 'function')
  const canResolveAgent = !!(sessionController && typeof sessionController.resolveAgent === 'function')
  const canCwd = !!(workingDirectory && typeof workingDirectory.set === 'function')
  const canCwdRead = !!(workingDirectory && typeof workingDirectory.get === 'function')
  const canCreateWorkspace = !!(workspaceRegistry && typeof workspaceRegistry.create === 'function')

  return {
    canPrompt,
    canState,
    canWait,
    canCwd,
    canCreateWorkspace,

    /** 能力清单：面板把它原样显示在界面上，升级后一眼看出哪一项没了。 */
    capabilities() {
      return {
        prompt: canPrompt,
        state: canState,
        wait: canWait,
        workingDirectory: canCwd,
        workspaceRegistry: canCreateWorkspace,
      }
    },

    agentFor(sessionId) {
      try {
        if (!agents || typeof agents.get !== 'function') return undefined
        return agents.get(sessionId)
      } catch {
        return undefined
      }
    },

    async resolveAgent(sessionId) {
      if (!canResolveAgent) return undefined
      try {
        const resolved = await sessionController.resolveAgent(sessionId)
        return resolved && resolved.agent
      } catch {
        return undefined
      }
    },

    getCwd(session) {
      if (!canCwdRead) return null
      try {
        return workingDirectory.get(session) || null
      } catch {
        return null
      }
    },

    async setCwd(agent, dir) {
      if (!canCwd) return false
      try {
        await workingDirectory.set(agent, dir)
        return true
      } catch {
        return false
      }
    },

    /** 把一段说明排进会话。返回 `{ok}` / `{ok:false,unsupported}` / `{ok:false,error}`。 */
    async prompt({ sessionId, requestId, text }) {
      if (!canPrompt) return { ok: false, unsupported: true }
      try {
        await sessionController.prompt({
          requestId,
          sessionId,
          mode: 'queue',
          content: [{ type: 'text', text }],
        }, new AbortController().signal)
        return { ok: true }
      } catch (error) {
        return { ok: false, error: messageOf(error) }
      }
    },

    async state(sessionId) {
      if (!canState) return null
      try {
        return await sessionController.state({ sessionId }, new AbortController().signal)
      } catch {
        return null
      }
    },

    async wait(sessionId, { timeoutMs = 1000, maxMessages = 60 } = {}) {
      if (!canWait) return { ok: false, unsupported: true }
      try {
        return await sessionController.wait({ sessionId, timeoutMs, maxMessages },
          new AbortController().signal)
      } catch (error) {
        return { ok: false, error: messageOf(error) }
      }
    },

    /** 工作区是否已登记（不支持时返回 null，调用方不要当成 false）。 */
    hasWorkspace(path) {
      if (!workspaceRegistry || typeof workspaceRegistry.list !== 'function') return null
      try {
        const list = workspaceRegistry.list() || []
        return list.some(item => item && item.path === path)
      } catch {
        return null
      }
    },

    /**
     * 确保工作区存在（可选能力）。
     *
     * 实测（隔离环境探针）：
     *   - `create(path, title?)` 是位置参数，返回 `{host, id, record}`，`record.title` 必须是字符串；
     *   - `list()` 返回 `{host, id, record}[]`；
     *   - `resolveByPath()` 返回 **Promise**，对不存在的路径还会抛 ENOENT——当同步值用会误判，所以不用它。
     *
     * 2026-12-09 事故：猜对象签名 + 用 resolveByPath 的返回值当同步结果，写出过 title 为对象的坏记录。
     * 现在：只用 list 判断存在、create(path, title) 创建、校验 record.title，形状不对就放弃。
     */
    async ensureWorkspace({ path, name }) {
      if (!canCreateWorkspace) return { ok: false, unsupported: true }
      if (typeof path !== 'string' || !path) return { ok: false, error: 'path must be a string' }
      const recordOf = (item) => (item && item.record ? item.record : item)
      try {
        if (typeof workspaceRegistry.list === 'function') {
          const existing = (workspaceRegistry.list() || [])
            .map(recordOf)
            .find(record => record && record.path === path)
          if (existing) {
            if (typeof existing.title !== 'string' || !existing.title) {
              return { ok: false, error: '已登记的工作区 title 不是字符串，拒绝复用（请人工检查）' }
            }
            return { ok: true, workspace: existing, reused: true }
          }
        }
        const title = typeof name === 'string' && name ? name : undefined
        const created = await workspaceRegistry.create(path, title)
        const record = recordOf(created)
        if (!record || typeof record !== 'object' || typeof record.title !== 'string' || !record.title) {
          return { ok: false, error: 'create 返回的记录形状不对（title 不是字符串），已放弃写入' }
        }
        return { ok: true, workspace: record, reused: false }
      } catch (error) {
        return { ok: false, error: messageOf(error) }
      }
    },
  }
}
