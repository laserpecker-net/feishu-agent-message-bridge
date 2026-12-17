package links

import "testing"

func TestKind(t *testing.T) {
	cases := map[string]string{
		"https://open.feishu.cn/docx/xyz": "feishu_doc",
		"https://x.larksuite.com/wiki/a":  "feishu_doc",
		"https://example.com/article":     "web",
		"https://mp.weixin.qq.com/s/abc":  "web",
	}
	for raw, want := range cases {
		if got, err := Kind(raw); err != nil || got != want {
			t.Fatalf("Kind(%q)=%q,%v 要 %q", raw, got, err, want)
		}
	}
	for _, raw := range []string{"", "ftp://x/y", "not-a-url", "javascript:alert(1)", "https://"} {
		if _, err := Kind(raw); err == nil {
			t.Fatalf("Kind(%q) 应报错", raw)
		}
	}
}

func TestValidTaskState(t *testing.T) {
	for _, ok := range []string{"running", "done", "failed"} {
		if !ValidTaskState(ok) {
			t.Fatalf("%q 应合法", ok)
		}
	}
	for _, bad := range []string{"queued", "cancelled", ""} {
		if ValidTaskState(bad) {
			t.Fatalf("%q 不应由机器回报", bad)
		}
	}
}
