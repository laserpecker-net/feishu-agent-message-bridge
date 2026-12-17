package config

import "testing"

func TestLoadRequiresDSN(t *testing.T) {
	t.Setenv("KB_DSN", "")
	if _, err := Load(); err == nil {
		t.Fatal("缺 KB_DSN 时必须报错，不能静默用空配置启动")
	}
}

func TestLoadDefaultsAddrs(t *testing.T) {
	t.Setenv("KB_DSN", "postgres:///kb")
	cfg, err := Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.PublicAddr != ":443" {
		t.Fatalf("PublicAddr=%q，要 %q", cfg.PublicAddr, ":443")
	}
	if cfg.InternalAddr != "127.0.0.1:8480" {
		t.Fatalf("InternalAddr=%q，要 %q", cfg.InternalAddr, "127.0.0.1:8480")
	}
	if cfg.KSAddr != "http://127.0.0.1:8477" {
		t.Fatalf("KSAddr=%q", cfg.KSAddr)
	}
	if cfg.Mode != "prod" {
		t.Fatalf("Mode=%q", cfg.Mode)
	}
}

func TestLoadTrimsTrailingSlash(t *testing.T) {
	t.Setenv("KB_DSN", "postgres:///kb")
	t.Setenv("KB_KS_ADDR", "http://127.0.0.1:8477/")
	cfg, err := Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if cfg.KSAddr != "http://127.0.0.1:8477" {
		t.Fatalf("KSAddr 末尾多了一个 /：%q", cfg.KSAddr)
	}
}

func TestLoadRejectsEmptyAddr(t *testing.T) {
	t.Setenv("KB_DSN", "postgres:///kb")
	t.Setenv("KB_PUBLIC_ADDR", "   ")
	cfg, err := Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	// 空白值回落到默认，不允许留空地址
	if cfg.PublicAddr != ":443" {
		t.Fatalf("空白 KB_PUBLIC_ADDR 应回落默认，得到 %q", cfg.PublicAddr)
	}
}
