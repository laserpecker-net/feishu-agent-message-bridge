package config

import (
	"log/slog"
	"strings"
	"testing"
)

func fakeEnv(pairs map[string]string) Getenv {
	return func(key string) string { return pairs[key] }
}

func TestLoadDefaults(t *testing.T) {
	cfg, err := Load(fakeEnv(nil))
	if err != nil {
		t.Fatalf("默认配置应当合法，得到 error：%v", err)
	}

	checks := []struct {
		name string
		got  any
		want any
	}{
		{"Listen", cfg.Listen, DefaultListen},
		{"DBDSN", cfg.DBDSN, DefaultDBDSN},
		{"DBMaxConns", cfg.DBMaxConns, DefaultDBMaxConns},
		{"BackupDir", cfg.BackupDir, DefaultBackupDir},
		{"AllowedOpenIDsFile", cfg.AllowedOpenIDsFile, DefaultAllowedOpenIDsFile},
		{"RateLimit", cfg.RateLimit, DefaultRateLimit},
		{"RetrieveBudgetMs", cfg.RetrieveBudgetMs, DefaultRetrieveBudgetMs},
		{"NotesMaxChars", cfg.NotesMaxChars, DefaultNotesMaxChars},
		{"TenantKey", cfg.TenantKey, ""},
		{"LogLevel", cfg.LogLevel, slog.LevelInfo},
		{"Scopes", strings.Join(cfg.Scopes, ","), DefaultScopes},
	}
	for _, c := range checks {
		if c.got != c.want {
			t.Errorf("%s 默认值 = %v，期望 %v", c.name, c.got, c.want)
		}
	}
}

func TestLoadOverrides(t *testing.T) {
	cfg, err := Load(fakeEnv(map[string]string{
		"KS_LISTEN":                "[::1]:8488",
		"KS_DB_DSN":                "postgres:///ks?host=/tmp&user=ks_test",
		"KS_DB_MAX_CONNS":          "4",
		"KS_BACKUP_DIR":            "/tmp/backup",
		"KS_SCOPES":                " company , team:ops ",
		"KS_ALLOWED_OPEN_IDS_FILE": "/tmp/allow",
		"KS_RATE_LIMIT":            "50",
		"KS_RETRIEVE_BUDGET_MS":    "320",
		"KS_LOG_LEVEL":             "debug",
		"KS_TENANT_KEY":            "tenant-1",
		"KS_NOTES_MAX_CHARS":       "2000",
	}))
	if err != nil {
		t.Fatalf("合法覆盖配置不应报错：%v", err)
	}
	if cfg.Listen != "[::1]:8488" {
		t.Errorf("Listen = %q", cfg.Listen)
	}
	if cfg.DBMaxConns != 4 || cfg.RateLimit != 50 || cfg.RetrieveBudgetMs != 320 || cfg.NotesMaxChars != 2000 {
		t.Errorf("数值项解析错误：%+v", cfg)
	}
	if got := strings.Join(cfg.Scopes, ","); got != "company,team:ops" {
		t.Errorf("Scopes = %q，期望 company,team:ops（去空白、保持顺序）", got)
	}
	if cfg.LogLevel != slog.LevelDebug {
		t.Errorf("LogLevel = %v", cfg.LogLevel)
	}
	if cfg.TenantKey != "tenant-1" {
		t.Errorf("TenantKey = %q", cfg.TenantKey)
	}
}

func TestLoadRejectsInvalid(t *testing.T) {
	cases := []struct {
		name    string
		env     map[string]string
		wantSub string // 错误信息里必须出现的关键词（告诉运维改哪一项）
	}{
		{"listen 全网卡", map[string]string{"KS_LISTEN": "0.0.0.0:8477"}, "KS_LISTEN"},
		{"listen 内网地址", map[string]string{"KS_LISTEN": "192.0.2.10:8477"}, "回环"},
		{"listen 空主机", map[string]string{"KS_LISTEN": ":8477"}, "KS_LISTEN"},
		{"listen 缺端口", map[string]string{"KS_LISTEN": "127.0.0.1"}, "KS_LISTEN"},
		{"listen 端口 0", map[string]string{"KS_LISTEN": "127.0.0.1:0"}, "端口"},
		{"listen 端口越界", map[string]string{"KS_LISTEN": "127.0.0.1:99999"}, "端口"},
		{"listen 主机名", map[string]string{"KS_LISTEN": "ks.example:8477"}, "KS_LISTEN"},
		{"conns 非数字", map[string]string{"KS_DB_MAX_CONNS": "abc"}, "KS_DB_MAX_CONNS"},
		{"conns 为零", map[string]string{"KS_DB_MAX_CONNS": "0"}, "KS_DB_MAX_CONNS"},
		{"conns 过大", map[string]string{"KS_DB_MAX_CONNS": "65"}, "KS_DB_MAX_CONNS"},
		{"scope personal", map[string]string{"KS_SCOPES": "personal"}, "KS_SCOPES"},
		{"scope 未知", map[string]string{"KS_SCOPES": "organization"}, "KS_SCOPES"},
		{"scope 全空", map[string]string{"KS_SCOPES": ","}, "KS_SCOPES"},
		{"rate 为零", map[string]string{"KS_RATE_LIMIT": "0"}, "KS_RATE_LIMIT"},
		{"budget 越界", map[string]string{"KS_RETRIEVE_BUDGET_MS": "401"}, "KS_RETRIEVE_BUDGET_MS"},
		{"notes 越界", map[string]string{"KS_NOTES_MAX_CHARS": "3401"}, "KS_NOTES_MAX_CHARS"},
		{"log 级别未知", map[string]string{"KS_LOG_LEVEL": "trace"}, "KS_LOG_LEVEL"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			_, err := Load(fakeEnv(c.env))
			if err == nil {
				t.Fatalf("期望拒绝启动，但配置被接受了：%v", c.env)
			}
			if !strings.Contains(err.Error(), c.wantSub) {
				t.Errorf("错误信息应包含 %q，实际：%v", c.wantSub, err)
			}
		})
	}
}

func TestLoadReportsAllProblemsAtOnce(t *testing.T) {
	_, err := Load(fakeEnv(map[string]string{
		"KS_LISTEN":          "0.0.0.0:8477",
		"KS_RATE_LIMIT":      "0",
		"KS_NOTES_MAX_CHARS": "9999",
	}))
	if err == nil {
		t.Fatal("期望报错")
	}
	for _, want := range []string{"KS_LISTEN", "KS_RATE_LIMIT", "KS_NOTES_MAX_CHARS"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("一次应报出全部问题，缺少 %q：%v", want, err)
		}
	}
}

func TestValidateListenAcceptsLoopback(t *testing.T) {
	for _, addr := range []string{
		"127.0.0.1:8477",
		"127.0.0.2:8477",
		"[::1]:8477",
		"localhost:8477",
		"LOCALHOST:8477",
	} {
		if err := validateListen(addr); err != nil {
			t.Errorf("回环地址 %q 应被接受，得到：%v", addr, err)
		}
	}
}

func TestParseScopes(t *testing.T) {
	ok := map[string]string{
		"company":             "company",
		"company,team:ops":    "company,team:ops",
		" company , company ": "company", // 去重 + 去空白
		"team:ops":            "team:ops",
	}
	for in, want := range ok {
		got, err := parseScopes(in)
		if err != nil {
			t.Errorf("parseScopes(%q) 报错：%v", in, err)
			continue
		}
		if strings.Join(got, ",") != want {
			t.Errorf("parseScopes(%q) = %v，期望 %q", in, got, want)
		}
	}

	for _, in := range []string{"", ",", "personal", "team:", "team:ops/../etc", "Company"} {
		if _, err := parseScopes(in); err == nil {
			t.Errorf("parseScopes(%q) 应被拒绝", in)
		}
	}
}

func TestParseLogLevel(t *testing.T) {
	cases := map[string]slog.Level{
		"debug":   slog.LevelDebug,
		"INFO":    slog.LevelInfo,
		"warn":    slog.LevelWarn,
		"warning": slog.LevelWarn,
		"error":   slog.LevelError,
	}
	for in, want := range cases {
		got, err := parseLogLevel(in)
		if err != nil || got != want {
			t.Errorf("parseLogLevel(%q) = %v, %v；期望 %v", in, got, err, want)
		}
	}
	if _, err := parseLogLevel("trace"); err == nil {
		t.Error("parseLogLevel(trace) 应被拒绝")
	}
}
