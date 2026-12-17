package web

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"
)

// ACMEHandler 只做两件事：
//  1. 把 Let's Encrypt 的 HTTP-01 校验文件（<dir>/.well-known/acme-challenge/…）供出去；
//  2. 其余请求 301 到 https。
//
// 为什么要由控制台自己提供：证书自动续期依赖 80 端口，原来那个占位服务上线后就会删掉，
// 不留这一条续期就会在 90 天后悄悄失败。
func ACMEHandler(dir string) http.Handler {
	root := filepath.Join(dir, ".well-known", "acme-challenge")
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet && strings.HasPrefix(r.URL.Path, "/.well-known/acme-challenge/") {
			name := filepath.Base(r.URL.Path)
			if name != "" && !strings.Contains(name, "..") {
				if info, err := os.Stat(filepath.Join(root, name)); err == nil && !info.IsDir() {
					http.ServeFile(w, r, filepath.Join(root, name))
					return
				}
			}
		}
		host := r.Host
		if host == "" {
			host = "localhost"
		}
		http.Redirect(w, r, "https://"+host+r.URL.RequestURI(), http.StatusMovedPermanently)
	})
}
