package auth

import (
	"fmt"
	"os"
	"strings"
	"sync"
)

// Machine 是白名单里的一台机器：`<open_id> <label> [姓名]`，与 KS 白名单同一格式。
type Machine struct {
	OpenID string
	Label  string
	Name   string
}

// Machines 是设备（桥）的身份名单。
//
// 语义与 AllowedOpenIDs 一致：文件读不了/解析不出 → 保留旧名单并报错；
// 启动时第一次失败则拒绝启动。**没有 token**：身份就是这一对自报值（spec §9.2 已接受的风险）。
type Machines struct {
	path string
	mu   sync.RWMutex
	set  map[string]Machine
}

func machineKey(openID, label string) string { return openID + "\x00" + label }

// LoadMachines 读并解析机器名单。
func LoadMachines(path string) (*Machines, error) {
	machines := &Machines{path: path}
	if err := machines.Reload(); err != nil {
		return nil, err
	}
	return machines, nil
}

// Reload 重读文件；失败保留旧名单。
func (m *Machines) Reload() error {
	raw, err := os.ReadFile(m.path)
	if err != nil {
		return fmt.Errorf("读机器名单 %s：%w（每行：<open_id> <label> [姓名]）", m.path, err)
	}
	set := map[string]Machine{}
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 2 || !strings.HasPrefix(fields[0], "ou_") || fields[1] == "" {
			continue
		}
		name := ""
		if len(fields) >= 3 {
			name = fields[len(fields)-1]
		}
		machine := Machine{OpenID: fields[0], Label: fields[1], Name: name}
		set[machineKey(machine.OpenID, machine.Label)] = machine
	}
	if len(set) == 0 {
		return fmt.Errorf("机器名单 %s 里没有一条合法记录（<open_id> <label> [姓名]）", m.path)
	}
	m.mu.Lock()
	m.set = set
	m.mu.Unlock()
	return nil
}

// Lookup 判断 (open_id, label) 是否在白名单里。
func (m *Machines) Lookup(openID, label string) (Machine, bool) {
	m.mu.RLock()
	defer m.mu.RUnlock()
	machine, ok := m.set[machineKey(openID, label)]
	return machine, ok
}

// Len 返回条数。
func (m *Machines) Len() int {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return len(m.set)
}
