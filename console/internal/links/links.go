// Package links 判断外部链接的类型（决定派给哪台机器去读）。
package links

import (
	"fmt"
	"net/url"
	"strings"
)

// 上限：太长的链接不是正常输入，先挡掉。
const MaxURLLength = 2000

// Kind 返回 url_kind（feishu_doc / web）。不认识的协议一律拒绝。
func Kind(raw string) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "", fmt.Errorf("链接是空的")
	}
	if len(trimmed) > MaxURLLength {
		return "", fmt.Errorf("链接太长（>%d 字符）", MaxURLLength)
	}
	parsed, err := url.Parse(trimmed)
	if err != nil {
		return "", fmt.Errorf("链接格式不对：%w", err)
	}
	if parsed.Scheme != "http" && parsed.Scheme != "https" {
		return "", fmt.Errorf("只收 http/https 链接")
	}
	if parsed.Host == "" {
		return "", fmt.Errorf("链接缺域名")
	}
	host := strings.ToLower(parsed.Hostname())
	if isFeishuHost(host) {
		return "feishu_doc", nil
	}
	return "web", nil
}

func isFeishuHost(host string) bool {
	for _, suffix := range []string{".feishu.cn", ".larksuite.com", ".larkoffice.com"} {
		if strings.HasSuffix(host, suffix) {
			return true
		}
	}
	return host == "feishu.cn" || host == "larksuite.com"
}

// ValidTaskState 校验设备回报的状态。
func ValidTaskState(state string) bool {
	switch state {
	case "running", "done", "failed":
		return true
	}
	return false
}
