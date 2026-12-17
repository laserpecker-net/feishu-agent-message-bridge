package auth

import (
	"fmt"
	"os"
	"strings"
	"sync"
)

// AllowedOpenIDs 是"允许登录的人"名单，格式与 KS 白名单同源：
// 每行 `<open_id> [label] [姓名]`，`#` 开头是注释，空行忽略。
//
// 语义：文件缺失/解析失败时**保留旧名单**并返回错误（不静默放行），
// 启动时第一次加载失败则拒绝启动（fail-closed）。
type AllowedOpenIDs struct {
	path string
	mu   sync.RWMutex
	ids  map[string]string // open_id(登录用的那个) -> 姓名（可能为空）
	// canonical: 登录 open_id -> 数据归属 open_id。
	// 飞书 open_id 按应用隔离：桥那个应用和"控制台"这个应用看到的 open_id 不同，
	// 但机器上报与写 KS 用的都是桥那个，所以登录后要折算到同一个归属人。
	canonical map[string]string
}

// LoadAllowed 读取并解析名单；文件不存在或一行都不合法则报错。
func LoadAllowed(path string) (*AllowedOpenIDs, error) {
	allowed := &AllowedOpenIDs{path: path}
	if err := allowed.Reload(); err != nil {
		return nil, err
	}
	return allowed, nil
}

// Reload 重新读文件；失败时保留旧名单。
func (a *AllowedOpenIDs) Reload() error {
	raw, err := os.ReadFile(a.path)
	if err != nil {
		return fmt.Errorf("读允许名单 %s：%w（先建文件：每行一个 open_id）", a.path, err)
	}
	ids := map[string]string{}
	canonical := map[string]string{}
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		fields := strings.Fields(line)
		openID := fields[0]
		if !strings.HasPrefix(openID, "ou_") || len(openID) < 8 {
			continue
		}
		// 支持三种写法：
		//   ou_xxx 张三                          （只有一个 open_id，姓名在后）
		//   ou_console ou_canonical 张三         （登录用 id + 数据归属 id + 姓名）
		//   ou_xxx owner-mac 张三                （沿用 KS 三字段格式时，第二段是机器名）
		name := ""
		if len(fields) >= 2 {
			name = fields[len(fields)-1]
		}
		ids[openID] = name
		if len(fields) >= 2 && strings.HasPrefix(fields[1], "ou_") && fields[1] != openID {
			canonical[openID] = fields[1]
			if _, exists := ids[fields[1]]; !exists {
				ids[fields[1]] = name // 归属人也能按名字查到，/api/me 才不会空
			}
		}
	}
	if len(ids) == 0 {
		return fmt.Errorf("允许名单 %s 里没有一条合法的 open_id（行格式：<open_id> [label] [姓名]）", a.path)
	}
	a.mu.Lock()
	a.ids = ids
	a.canonical = canonical
	a.mu.Unlock()
	return nil
}

// Contains 判断某人是否允许登录。
func (a *AllowedOpenIDs) Contains(openID string) bool {
	a.mu.RLock()
	defer a.mu.RUnlock()
	_, ok := a.ids[openID]
	return ok
}

// Name 返回名单里登记的名字（可能为空）。
func (a *AllowedOpenIDs) Name(openID string) string {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return a.ids[openID]
}

// Resolve 把"登录用的 open_id"折算成"数据归属 open_id"。
// 名单里没配映射时，两者相同（单应用场景）。
func (a *AllowedOpenIDs) Resolve(openID string) (string, bool) {
	a.mu.RLock()
	defer a.mu.RUnlock()
	if _, ok := a.ids[openID]; !ok {
		return "", false
	}
	if mapped, ok := a.canonical[openID]; ok && mapped != "" {
		return mapped, true
	}
	return openID, true
}

// Len 返回名单条数（健康检查与日志用）。
func (a *AllowedOpenIDs) Len() int {
	a.mu.RLock()
	defer a.mu.RUnlock()
	return len(a.ids)
}
