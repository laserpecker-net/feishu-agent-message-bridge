// Package policy 是 KS 的**唯一授权判定点**（KS-SPEC.md §4.2/§4.4、KS-IMPLEMENTATION.md §6）。
//
// 为什么单独一个包：读授权 v1 恒真、v2 要做；写授权 v1 = "以本人名义"。
// 把这些判定散在 handler 里，v2 就是一次重写；集中在这里，v2 只改一个文件，
// handler 一行不动（判据：`grep -rn "scope ==\|role(" internal/httpapi` 为空）。
package policy

import (
	"feishu.local/knowledge/internal/auth"
)

// Actor 是身份（唯一定义在 internal/auth，这里只是别名，避免两个结构体各自演化）。
type Actor = auth.Actor

// Action 是可判定授权的动作。
type Action string

const (
	ActionRead   Action = "read"   // /v1/retrieve、GET /v1/teachings
	ActionWrite  Action = "write"  // POST /v1/teachings（owner 必须是本人）
	ActionRevoke Action = "revoke" // POST /v1/teachings/{id}/revoke（白名单内互相纠错）
	ActionReport Action = "report" // GET /v1/report（团队透明）
)

// Subject 是被判定的对象。
type Subject struct {
	Owner  string // 条目 owner_open_id；ActionWrite 时表示"打算以谁的名义发布"
	Scope  string // company / team:<id>（v1 只写 company）
	Status string // active / revoked（v1 检索只认 active）
}

// Allowed 是唯一的授权判定入口。
//
// v1 规则（KS-SPEC.md §4.2）：
//   - Write：只能以自己的名义发布（owner 必须等于 actor.OpenID）——不能替别人署名；
//   - Revoke：白名单内任一人可撤任一条（平级纠错权），不做 owner 校验；
//   - Report：团队透明，恒真；
//   - Read：v1 恒真（试点：白名单内全部可见），v2 在这里换成查组织/主题/密级；
//   - 未知动作：false（fail closed，别让拼错的动作名变成"默认放开"）。
func Allowed(action Action, actor Actor, subject Subject) bool {
	switch action {
	case ActionWrite:
		return subject.Owner != "" && subject.Owner == actor.OpenID
	case ActionRevoke, ActionReport, ActionRead:
		return true
	default:
		return false
	}
}

// Visible 是读路径的可见性判定（检索 / 列表 / usage / report 全走它）。
// v1 = Allowed(ActionRead, ...) 恒真；保留成独立函数是因为调用点读起来更直白，
// 但**判定逻辑只有 Allowed 一处**（不复制规则）。
func Visible(actor Actor, subject Subject) bool {
	return Allowed(ActionRead, actor, subject)
}

// ScopeAllowed 判断请求里的 scope 是否在本部署允许的范围内（KS_SCOPES）。
// 放在 policy 里是为了让 handler 不出现 scope 比较；`personal` 永远不在允许集合里
// （本地私有内容不上 KS，KS-SPEC.md §0/§1）。
func ScopeAllowed(scope string, allowedScopes []string) bool {
	if scope == "" {
		return false
	}
	for _, allowed := range allowedScopes {
		if scope == allowed {
			return true
		}
	}
	return false
}
