// Package config 从环境变量读服务配置。
//
// 约定：凭证只从 0600 的 /etc/feishu-kb/env 来，代码里不出现任何默认密钥；
// 缺关键项（DSN）时启动就失败并说明下一步，不静默降级（AGENTS.md §1）。
package config

import (
	"fmt"
	"os"
	"strconv"
	"strings"
)

// Config 是进程启动所需的全部配置；缺项在 Load 里一次报清。
type Config struct {
	// PublicAddr 是对公网监听的地址（只为浏览器与登录服务）。
	PublicAddr string
	// InternalAddr 是对内网/tailnet 监听的地址（额外承载设备 API /v1/*）。
	InternalAddr string
	// DSN 是 PG 库 kb 的连接串（unix socket + peer 认证，不监听公网）。
	DSN string
	// KSAddr 是 KS 的回环地址，例如 http://127.0.0.1:8477。
	KSAddr string
	// OAuthAppID / OAuthSecret 是新建飞书应用的凭证。
	OAuthAppID    string
	OAuthSecret   string
	OAuthRedirect string
	// OAuthScope 是授权时要的权限；登录只要基础信息，默认空（不额外索权）。
	OAuthScope string
	// AllowedOpenIDsFile 是允许登录的人（与 KS 白名单同一格式）。
	AllowedOpenIDsFile string
	// AllowedMachinesFile 是允许同步的机器（`<open_id> <label> [姓名]`，与 KS 白名单同格式）。
	AllowedMachinesFile string
	// CookieSecure 生产必须为 true（HTTPS）；本地 http 联调可设 false。
	CookieSecure bool
	// SessionTTLHours 登录会话有效期（默认 168 小时 = 7 天）。
	SessionTTLHours int
	// ACMEAddr / ACMEDir：80 端口只用来供 Let's Encrypt 续期校验（空地址则不开）。
	ACMEAddr string
	ACMEDir  string
	// TLSCert / TLSKey：公网监听器用它们跑 HTTPS（为空则明文，仅本地联调）。
	TLSCert string
	TLSKey  string
	// Mode 是运行模式（prod / dev），只用于日志与健康响应。
	Mode string
}

const (
	defaultPublicAddr   = ":443"
	defaultInternalAddr = "127.0.0.1:8480"
	defaultKSAddr       = "http://127.0.0.1:8477"
	defaultMode         = "prod"
	// 会话 7 天：与 spec §9.1 的 Cookie Max-Age 一致。
	defaultSessionTTLHours = 168
	// 80 端口只服务证书校验；目录与 acme.sh 的 --webroot 保持一致。
	defaultACMEAddr = "0.0.0.0:80"
	defaultACMEDir  = "/var/www/acme"
)

func getenvBool(key string, fallback bool) bool {
	value := strings.ToLower(strings.TrimSpace(os.Getenv(key)))
	switch value {
	case "1", "true", "yes", "on":
		return true
	case "0", "false", "no", "off":
		return false
	}
	return fallback
}

func getenvInt(key string, fallback int) int {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" {
		return fallback
	}
	parsed, err := strconv.Atoi(value)
	if err != nil || parsed <= 0 {
		return fallback
	}
	return parsed
}

func getenv(key, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return fallback
}

// Load 读环境变量；缺 DSN 时返回带"下一步"的错误，而不是空配置。
func Load() (*Config, error) {
	mode := getenv("KB_MODE", defaultMode)
	cfg := &Config{
		PublicAddr:          getenv("KB_PUBLIC_ADDR", defaultPublicAddr),
		InternalAddr:        getenv("KB_INTERNAL_ADDR", defaultInternalAddr),
		DSN:                 strings.TrimSpace(os.Getenv("KB_DSN")),
		KSAddr:              strings.TrimRight(getenv("KB_KS_ADDR", defaultKSAddr), "/"),
		OAuthAppID:          strings.TrimSpace(os.Getenv("KB_OAUTH_APP_ID")),
		OAuthSecret:         strings.TrimSpace(os.Getenv("KB_OAUTH_APP_SECRET")),
		OAuthRedirect:       strings.TrimSpace(os.Getenv("KB_OAUTH_REDIRECT")),
		OAuthScope:          strings.TrimSpace(os.Getenv("KB_OAUTH_SCOPE")),
		AllowedOpenIDsFile:  strings.TrimSpace(os.Getenv("KB_ALLOWED_OPEN_IDS_FILE")),
		AllowedMachinesFile: strings.TrimSpace(os.Getenv("KB_ALLOWED_MACHINES_FILE")),
		CookieSecure:        getenvBool("KB_COOKIE_SECURE", mode != "dev"),
		SessionTTLHours:     getenvInt("KB_SESSION_TTL_HOURS", defaultSessionTTLHours),
		ACMEAddr:            getenv("KB_ACME_ADDR", defaultACMEAddr),
		ACMEDir:             getenv("KB_ACME_DIR", defaultACMEDir),
		TLSCert:             strings.TrimSpace(os.Getenv("KB_TLS_CERT")),
		TLSKey:              strings.TrimSpace(os.Getenv("KB_TLS_KEY")),
		Mode:                mode,
	}
	if cfg.DSN == "" {
		return nil, fmt.Errorf("缺 KB_DSN：在 /etc/feishu-kb/env 里配 PostgreSQL DSN" +
			"（/var/run/postgresql unix socket + peer 认证，不要监听公网），然后重启服务")
	}
	if cfg.PublicAddr == "" || cfg.InternalAddr == "" {
		return nil, fmt.Errorf("监听地址不能为空：KB_PUBLIC_ADDR=%q KB_INTERNAL_ADDR=%q",
			cfg.PublicAddr, cfg.InternalAddr)
	}
	return cfg, nil
}
