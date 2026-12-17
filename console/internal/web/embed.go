// Package web 把单页与帮助文案嵌进二进制（无构建链）。
//
// 为什么不用 npm 构建：仓库里唯一的 JS 构建是 DSH 插件；为控制台再养一套构建链
// 只会多一个"线上和源码不一致"的来源。页面是表格 + 表单，原生 ES module 够用。
package web

import (
	"embed"
	"io/fs"
	"net/http"
	"strings"
)

//go:embed static
var assets embed.FS

// staticFS 是去掉前缀后的静态文件系统。
func staticFS() fs.FS {
	sub, err := fs.Sub(assets, "static")
	if err != nil {
		panic(err) // 编译期就存在的目录，取不到说明 embed 写错了
	}
	return sub
}

// StaticHandler 提供 /、/app.js、/style.css 等静态文件；找不到就是 404（不回退首页）。
//
// 带 no-cache：静态资源随二进制发布，浏览器缓存住旧版会让"改完没生效"看起来像没修好。
func StaticHandler() http.Handler {
	files := http.FileServer(http.FS(staticFS()))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache")
		files.ServeHTTP(w, r)
	})
}

// Section 是帮助页的一节。
type Section struct {
	Heading string `json:"heading"`
	Body    string `json:"body"`
}

// Help 解析 help.md（`## ` 开头是新一节）；文案只有这一个来源，前端不硬编码。
func Help() ([]Section, error) {
	raw, err := fs.ReadFile(staticFS(), "help.md")
	if err != nil {
		return nil, err
	}
	sections := make([]Section, 0, 8)
	current := Section{Heading: "帮助"}
	var body strings.Builder
	flush := func() {
		if strings.TrimSpace(body.String()) != "" || current.Heading != "帮助" {
			current.Body = strings.TrimSpace(body.String())
			sections = append(sections, current)
		}
		body.Reset()
	}
	for _, line := range strings.Split(string(raw), "\n") {
		if strings.HasPrefix(line, "## ") {
			flush()
			current = Section{Heading: strings.TrimSpace(strings.TrimPrefix(line, "## "))}
			continue
		}
		if strings.HasPrefix(line, "# ") {
			continue
		}
		body.WriteString(line)
		body.WriteString("\n")
	}
	flush()
	return sections, nil
}
