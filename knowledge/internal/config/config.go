// Package config 解析 KS 的环境变量（KS-IMPLEMENTATION.md §1）与白名单文件（KS-SPEC.md §4.1）。
//
// 纪律：配置读不到 / 非法时**启动失败并说明下一步**，绝不静默降级成默认值——
// 静默降级会把故障搬到"某条请求莫名其妙 403"这种更难观察的地方。
package config

import (
	"fmt"
	"log/slog"
	"math"
	"net"
	"os"
	"regexp"
	"strconv"
	"strings"
)

// 默认值：与 KS-IMPLEMENTATION.md §1 的表逐项一致。
const (
	DefaultListen             = "127.0.0.1:8477"
	DefaultDBDSN              = "postgres:///ks?host=/var/run/postgresql&user=feishu_knowledge"
	DefaultDBMaxConns         = 8
	DefaultBackupDir          = "/srv/feishu-knowledge/backup"
	DefaultScopes             = "company"
	DefaultAllowedOpenIDsFile = "/etc/feishu-knowledge/allowed-open-ids"
	DefaultRateLimit          = 20
	DefaultRetrieveBudgetMs   = 300
	DefaultLogLevel           = "info"
	DefaultNotesMaxChars      = 3400
)

// 上限来自契约，不是拍脑袋：
//   - notes 组预算 4000 字里 charter 占 600（KS-SPEC.md §5.2）
//   - 客户端 read 超时 400 ms，服务端默认预算 300 ms（KS-PROTOCOL.md §3）
const (
	maxNotesMaxChars    = 3400
	maxRetrieveBudgetMs = 400
	maxDBMaxConns       = 64
	maxRateLimit        = 1000
)

// scopePattern：v1 只允许 `company`，开 team 时形如 `team:ops`；`personal` 永不上 KS（KS-SPEC.md §0/§1）。
var scopePattern = regexp.MustCompile(`^(company|team:[A-Za-z0-9._-]{1,32})$`)

// Config 是 KS 的全部运行期配置。
type Config struct {
	Listen             string     // KS_LISTEN：必须是回环，否则拒绝启动
	DBDSN              string     // KS_DB_DSN：unix socket + peer，不写密码
	DBMaxConns         int        // KS_DB_MAX_CONNS：pgxpool 上限
	BackupDir          string     // KS_BACKUP_DIR：pg_dump -Fc 输出目录
	Scopes             []string   // KS_SCOPES：允许写入的 scope 白名单
	AllowedOpenIDsFile string     // KS_ALLOWED_OPEN_IDS_FILE：白名单文件路径
	RateLimit          int        // KS_RATE_LIMIT：每个 open_id 每秒请求数
	RetrieveBudgetMs   int        // KS_RETRIEVE_BUDGET_MS：/v1/retrieve 服务端默认预算
	LogLevel           slog.Level // KS_LOG_LEVEL
	TenantKey          string     // KS_TENANT_KEY：v1 单租户，仅落库备用
	NotesMaxChars      int        // KS_NOTES_MAX_CHARS：notes 组字数上限默认值
}

// Getenv 是环境变量读取函数；传 nil 表示读进程环境（测试里注入假环境）。
type Getenv func(key string) string

// Load 读取并校验全部配置；任何一项非法都返回 error（调用方应拒绝启动）。
func Load(getenv Getenv) (Config, error) {
	if getenv == nil {
		getenv = os.Getenv
	}

	cfg := Config{}
	var errs []string

	cfg.Listen = str(getenv, "KS_LISTEN", DefaultListen)
	if err := validateListen(cfg.Listen); err != nil {
		errs = append(errs, err.Error())
	}

	cfg.DBDSN = str(getenv, "KS_DB_DSN", DefaultDBDSN)

	cfg.DBMaxConns = DefaultDBMaxConns
	if v, err := parseInt(getenv, "KS_DB_MAX_CONNS", DefaultDBMaxConns); err != nil {
		errs = append(errs, err.Error())
	} else if v < 1 || v > maxDBMaxConns {
		errs = append(errs, fmt.Sprintf("KS_DB_MAX_CONNS=%d 越界：允许 1..%d（4 vCPU 默认 8）", v, maxDBMaxConns))
	} else {
		cfg.DBMaxConns = v
	}

	cfg.BackupDir = str(getenv, "KS_BACKUP_DIR", DefaultBackupDir)

	cfg.Scopes = nil
	if scopes, err := parseScopes(str(getenv, "KS_SCOPES", DefaultScopes)); err != nil {
		errs = append(errs, err.Error())
	} else {
		cfg.Scopes = scopes
	}

	cfg.AllowedOpenIDsFile = str(getenv, "KS_ALLOWED_OPEN_IDS_FILE", DefaultAllowedOpenIDsFile)

	cfg.RateLimit = DefaultRateLimit
	if v, err := parseInt(getenv, "KS_RATE_LIMIT", DefaultRateLimit); err != nil {
		errs = append(errs, err.Error())
	} else if v < 1 || v > maxRateLimit {
		errs = append(errs, fmt.Sprintf("KS_RATE_LIMIT=%d 越界：允许 1..%d", v, maxRateLimit))
	} else {
		cfg.RateLimit = v
	}

	cfg.RetrieveBudgetMs = DefaultRetrieveBudgetMs
	if v, err := parseInt(getenv, "KS_RETRIEVE_BUDGET_MS", DefaultRetrieveBudgetMs); err != nil {
		errs = append(errs, err.Error())
	} else if v < 1 || v > maxRetrieveBudgetMs {
		errs = append(errs, fmt.Sprintf("KS_RETRIEVE_BUDGET_MS=%d 越界：允许 1..%d（客户端 read 超时 400 ms）", v, maxRetrieveBudgetMs))
	} else {
		cfg.RetrieveBudgetMs = v
	}

	cfg.LogLevel = slog.LevelInfo
	if level, err := parseLogLevel(str(getenv, "KS_LOG_LEVEL", DefaultLogLevel)); err != nil {
		errs = append(errs, err.Error())
	} else {
		cfg.LogLevel = level
	}

	cfg.TenantKey = str(getenv, "KS_TENANT_KEY", "")

	cfg.NotesMaxChars = DefaultNotesMaxChars
	if v, err := parseInt(getenv, "KS_NOTES_MAX_CHARS", DefaultNotesMaxChars); err != nil {
		errs = append(errs, err.Error())
	} else if v < 1 || v > maxNotesMaxChars {
		errs = append(errs, fmt.Sprintf("KS_NOTES_MAX_CHARS=%d 越界：允许 1..%d（= 4000 − charter 600）", v, maxNotesMaxChars))
	} else {
		cfg.NotesMaxChars = v
	}

	if len(errs) > 0 {
		return Config{}, fmt.Errorf("配置非法（%d 项）：\n  - %s", len(errs), strings.Join(errs, "\n  - "))
	}
	return cfg, nil
}

// str：未设置或值为空白一律走默认值（默认值都在 §1 表格里，越简单越不容易误配）。
func str(getenv Getenv, key, def string) string {
	if v := strings.TrimSpace(getenv(key)); v != "" {
		return v
	}
	return def
}

func parseInt(getenv Getenv, key string, def int) (int, error) {
	raw := str(getenv, key, "")
	if raw == "" {
		return def, nil
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		return 0, fmt.Errorf("%s=%q 不是整数", key, raw)
	}
	return v, nil
}

func parseScopes(raw string) ([]string, error) {
	parts := strings.Split(raw, ",")
	seen := make(map[string]bool, len(parts))
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		if !scopePattern.MatchString(p) {
			return nil, fmt.Errorf("KS_SCOPES 里的 %q 非法：只允许 `company` 或 `team:<id>`（`personal` 永不上 KS）", p)
		}
		if seen[p] {
			continue
		}
		seen[p] = true
		out = append(out, p)
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("KS_SCOPES=%q 解析后为空：至少要允许一个 scope（默认 `company`）", raw)
	}
	return out, nil
}

func parseLogLevel(raw string) (slog.Level, error) {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "debug":
		return slog.LevelDebug, nil
	case "info":
		return slog.LevelInfo, nil
	case "warn", "warning":
		return slog.LevelWarn, nil
	case "error":
		return slog.LevelError, nil
	default:
		return 0, fmt.Errorf("KS_LOG_LEVEL=%q 非法：只允许 debug/info/warn/error", raw)
	}
}

// validateListen 要求监听地址是回环（127.0.0.1 / ::1 / localhost）且带合法端口。
// 这是"误开公网"的唯一一道应用层闸门（KS-IMPLEMENTATION.md §1）。
func validateListen(addr string) error {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return fmt.Errorf("KS_LISTEN=%q 不是 host:port：%v（默认 %s）", addr, err, DefaultListen)
	}
	if port == "" {
		return fmt.Errorf("KS_LISTEN=%q 缺少端口（默认 %s）", addr, DefaultListen)
	}
	n, err := strconv.Atoi(port)
	if err != nil || n < 1 || n > math.MaxUint16 {
		return fmt.Errorf("KS_LISTEN=%q 的端口 %q 非法：允许 1..65535", addr, port)
	}
	if strings.EqualFold(host, "localhost") {
		return nil
	}
	ip := net.ParseIP(host)
	if ip == nil {
		return fmt.Errorf("KS_LISTEN=%q 的主机 %q 非法：必须是回环地址 127.0.0.1 / ::1 / localhost", addr, host)
	}
	if !ip.IsLoopback() {
		return fmt.Errorf("KS_LISTEN=%q 不是回环地址（拒绝启动）：8477 只允许绑定 127.0.0.1，外部访问一律走 SSH 隧道（KS-RUNBOOK.md §2.2）", addr)
	}
	return nil
}
