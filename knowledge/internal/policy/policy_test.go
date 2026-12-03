package policy

import (
	"testing"

	"feishu.local/knowledge/internal/auth"
)

const (
	ownerOpenID = "ou_test0000000000000000000000000001"
	peerOpenID  = "ou_test0000000000000000000000000002"
)

func actor(openID string) Actor {
	return Actor{
		OpenID: openID,
		Label:  "mac",
		Name:   "某人",
		Origin: auth.OriginOf(openID, "mac"),
	}
}

func TestAllowedTable(t *testing.T) {
	owner := actor(ownerOpenID)
	other := actor(peerOpenID) // 白名单内另一个人：可撤、可读，但不能替 owner 署名

	cases := []struct {
		name    string
		action  Action
		actor   Actor
		subject Subject
		want    bool
	}{
		// 写：只能以本人名义
		{"写自己条目", ActionWrite, owner, Subject{Owner: ownerOpenID, Scope: "company", Status: "active"}, true},
		{"写别人条目（替人署名）", ActionWrite, other, Subject{Owner: ownerOpenID}, false},
		{"写入无 owner（未解析出主体）", ActionWrite, owner, Subject{Owner: ""}, false},

		// 撤回：白名单内任一人可撤任一条（互相纠错）
		{"撤回自己的", ActionRevoke, owner, Subject{Owner: ownerOpenID, Status: "active"}, true},
		{"撤回别人的", ActionRevoke, other, Subject{Owner: ownerOpenID, Status: "active"}, true},

		// 读 / 报告：v1 恒真
		{"读别人的", ActionRead, other, Subject{Owner: ownerOpenID, Scope: "company"}, true},
		{"读空主体", ActionRead, Actor{}, Subject{}, true},
		{"读 team scope", ActionRead, other, Subject{Owner: ownerOpenID, Scope: "team:ops"}, true},
		{"报告", ActionReport, other, Subject{}, true},

		// fail closed：未知动作/拼错的动作名不能等于放开
		{"未知动作", Action("delete"), owner, Subject{Owner: ownerOpenID}, false},
		{"空动作", Action(""), owner, Subject{Owner: ownerOpenID}, false},
	}

	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := Allowed(c.action, c.actor, c.subject); got != c.want {
				t.Errorf("Allowed(%q, %s, %+v) = %v，期望 %v", c.action, c.actor.OpenID, c.subject, got, c.want)
			}
		})
	}
}

// Visible 必须与 Allowed(ActionRead, …) 完全一致——不允许出现第二套读判定。
func TestVisibleMatchesReadAction(t *testing.T) {
	actors := []Actor{actor(ownerOpenID), actor(peerOpenID), {}}
	subjects := []Subject{
		{},
		{Owner: ownerOpenID, Scope: "company", Status: "active"},
		{Owner: ownerOpenID, Scope: "company", Status: "revoked"},
		{Owner: peerOpenID, Scope: "team:ops"},
	}
	for _, a := range actors {
		for _, s := range subjects {
			want := Allowed(ActionRead, a, s)
			if got := Visible(a, s); got != want {
				t.Errorf("Visible(%s,%+v) = %v，但与 Allowed(ActionRead) = %v 不一致", a.OpenID, s, got, want)
			}
			if !want {
				t.Errorf("v1 读必须恒真：Actor=%s Subject=%+v", a.OpenID, s)
			}
		}
	}
}

func TestScopeAllowed(t *testing.T) {
	company := []string{"company"}
	both := []string{"company", "team:ops"}

	cases := []struct {
		name    string
		scope   string
		allowed []string
		want    bool
	}{
		{"company 允许", "company", company, true},
		{"team:ops 未开", "team:ops", company, false},
		{"team:ops 已开", "team:ops", both, true},
		{"personal 永不允许", "personal", both, false},
		{"空 scope", "", both, false},
		{"大小写不同不算相同", "Company", company, false},
		{"空允许集合", "company", nil, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := ScopeAllowed(c.scope, c.allowed); got != c.want {
				t.Errorf("ScopeAllowed(%q, %v) = %v，期望 %v", c.scope, c.allowed, got, c.want)
			}
		})
	}
}

// 写权与 owner 的绑定是"以本人名义"的核心不变量：actor 换了，判定必须跟着变。
func TestWriteBindsOwnerToActor(t *testing.T) {
	subject := Subject{Owner: ownerOpenID, Scope: "company", Status: "active"}
	if !Allowed(ActionWrite, actor(ownerOpenID), subject) {
		t.Fatal("本人写自己的条目应允许")
	}
	for _, otherID := range []string{peerOpenID, "ou_test0000000000000000000000000003", ""} {
		if Allowed(ActionWrite, actor(otherID), subject) {
			t.Errorf("open_id=%q 不应能以 %s 的名义写入", otherID, ownerOpenID)
		}
	}
}
