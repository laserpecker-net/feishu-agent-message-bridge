package config

import (
	"bufio"
	"fmt"
	"io"
	"log/slog"
	"os"
	"regexp"
	"sort"
	"strings"
)

// 身份格式（KS-SPEC.md §4.1）。定义在这里是因为白名单解析是第一个消费者，
// internal/auth 直接复用同一份判定——全仓只允许这一处正则。
var (
	openIDPattern = regexp.MustCompile(`^ou_[A-Za-z0-9]{8,64}$`)
	labelPattern  = regexp.MustCompile(`^[A-Za-z0-9._-]{1,32}$`)
)

// ValidOpenID 判断飞书 open_id 是否合法（`ou_` + 8..64 位字母数字）。
func ValidOpenID(s string) bool { return openIDPattern.MatchString(s) }

// ValidLabel 判断机器短名是否合法（`[A-Za-z0-9._-]{1,32}`）。
func ValidLabel(s string) bool { return labelPattern.MatchString(s) }

// Entry 是白名单的一行：一台机器。
type Entry struct {
	OpenID string // ou_…
	Label  string // 机器短名，显式配置，不依赖 hostname
	Name   string // 飞书显示名，只用于显示与台账，不参与鉴权；可含空格/中文
}

// Whitelist 是 `(open_id, label)` 的集合。nil 值安全：全部方法在 nil 上返回"不在名单里"。
type Whitelist struct {
	entries map[string]Entry // key = openID + "|" + label
}

// ParseWhitelist 解析白名单内容（KS-RUNBOOK §3.7 的三列表）。
//
// 规则：
//   - 空白分隔：`<open_id> <label> [姓名...]`；姓名可含空格/中文
//   - 整行 `#` 注释、行内 `#` 之后是备注（如 `owner-mac 主人   # 日常 + 运维`）
//   - 一行里用逗号分隔多台机也接受（RUNBOOK §3.4）
//   - **坏行跳过并 WARN**，不阻断启动；重复 `(open_id,label)` 以最后一行为准
//   - 白名单为空不是错误（RUNBOOK §3.3：照常启动，所有请求 403）
func ParseWhitelist(r io.Reader, logger *slog.Logger) (*Whitelist, error) {
	w := &Whitelist{entries: make(map[string]Entry)}

	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 0, 64*1024), 1<<20)

	lineNo := 0
	for sc.Scan() {
		lineNo++
		raw := sc.Text()
		line := strings.TrimSpace(strings.TrimPrefix(raw, "\ufeff"))
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if i := strings.Index(line, "#"); i >= 0 { // 行内备注
			line = strings.TrimSpace(line[:i])
		}
		if line == "" {
			continue
		}

		// 先解析完这一行的所有条目，全部合法才提交：不允许"半行生效"
		parsed := make([]Entry, 0, 1)
		lineOK := true
		for _, seg := range strings.Split(line, ",") {
			seg = strings.TrimSpace(seg)
			if seg == "" {
				continue
			}
			entry, err := parseEntry(seg)
			if err != nil {
				warnf(logger, "白名单行被跳过", "line", lineNo, "reason", err.Error(), "text", seg)
				lineOK = false
				break
			}
			if entry.Name == "" {
				warnf(logger, "白名单行缺少姓名列（只影响显示与台账）", "line", lineNo, "open_id", entry.OpenID, "label", entry.Label)
			}
			parsed = append(parsed, entry)
		}
		if !lineOK {
			continue
		}
		for _, entry := range parsed {
			w.entries[entryKey(entry.OpenID, entry.Label)] = entry // 重复：后者为准
		}
	}
	if err := sc.Err(); err != nil {
		return nil, fmt.Errorf("读白名单失败：%w", err)
	}
	return w, nil
}

// LoadWhitelist 读白名单文件。文件缺失 / 不可读是错误（没名单 = 没法鉴权，
// 必须让运维看到明确的下一步，而不是起来一个全 403 的进程）。
func LoadWhitelist(path string, logger *slog.Logger) (*Whitelist, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, fmt.Errorf("打开白名单 %s 失败：%w（按 KS-RUNBOOK.md §3.3 建 0600 文件，一行一台机 `<open_id> <label> <姓名>`）", path, err)
	}
	defer f.Close()

	w, err := ParseWhitelist(f, logger)
	if err != nil {
		return nil, fmt.Errorf("解析白名单 %s：%w", path, err)
	}
	if w.AllowedCount() == 0 {
		warnf(logger, "白名单为空：KS 照常启动，但所有请求都会 403", "file", path)
	}
	return w, nil
}

// ReloadWhitelist 重新读白名单文件（SIGHUP 热载用；解析逻辑与 LoadWhitelist 共用，不复制）。
//
// 成功返回新快照；失败返回 previous 与 error——**调用方据此保留旧名单**：
// 改错一次文件不该把所有人挡在门外（静默空转比启动失败更难观察，但这里旧名单仍然有效）。
func ReloadWhitelist(path string, previous *Whitelist, logger *slog.Logger) (*Whitelist, error) {
	next, err := LoadWhitelist(path, logger)
	if err != nil {
		return previous, err
	}
	return next, nil
}

// Lookup 校验 `(open_id, label)` 是否同时命中某一行；必须按机器配对，不是按人授权。
func (w *Whitelist) Lookup(openID, label string) (Entry, bool) {
	if w == nil {
		return Entry{}, false
	}
	e, ok := w.entries[entryKey(openID, label)]
	return e, ok
}

// AllowedCount 是白名单行数（= 能看到全部内容的人数 / 机器数）。
// 对应 /healthz 的 `allowed_open_ids`（KS-RUNBOOK §3.7 的核对口径：与台账未移除行数一致）。
func (w *Whitelist) AllowedCount() int {
	if w == nil {
		return 0
	}
	return len(w.entries)
}

// HasOpenID 判断某 open_id 是否出现在名单里（任一 label 命中即可）。
// 只给 `/healthz` 的 `you_allowed` 用：回答"我是否还在白名单"，不暴露 label 细节。
func (w *Whitelist) HasOpenID(openID string) bool {
	if w == nil || openID == "" {
		return false
	}
	for _, e := range w.entries {
		if e.OpenID == openID {
			return true
		}
	}
	return false
}

// Entries 按 `(open_id, label)` 排序返回全部条目，保证输出顺序确定。
func (w *Whitelist) Entries() []Entry {
	if w == nil {
		return nil
	}
	out := make([]Entry, 0, len(w.entries))
	for _, e := range w.entries {
		out = append(out, e)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].OpenID != out[j].OpenID {
			return out[i].OpenID < out[j].OpenID
		}
		return out[i].Label < out[j].Label
	})
	return out
}

func entryKey(openID, label string) string { return openID + "|" + label }

func parseEntry(seg string) (Entry, error) {
	fields := strings.Fields(seg)
	if len(fields) < 2 {
		return Entry{}, fmt.Errorf("列数不足，需要 `<open_id> <label> [姓名]`")
	}
	entry := Entry{OpenID: fields[0], Label: fields[1], Name: strings.Join(fields[2:], " ")}
	if !ValidOpenID(entry.OpenID) {
		return Entry{}, fmt.Errorf("open_id 格式非法 %q（期望 `ou_` + 8..64 位字母数字）", entry.OpenID)
	}
	if !ValidLabel(entry.Label) {
		return Entry{}, fmt.Errorf("label 格式非法 %q（期望 `[A-Za-z0-9._-]{1,32}`）", entry.Label)
	}
	return entry, nil
}

func warnf(logger *slog.Logger, msg string, args ...any) {
	if logger == nil {
		return
	}
	logger.Warn(msg, args...)
}
