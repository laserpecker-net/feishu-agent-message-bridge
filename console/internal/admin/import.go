// Package admin 是一次性运维动作：导入候选、导出条目、跑迁移。
//
// 这些是"装一次/迁一次"的命令，不是日常入口——日常入口是网页（spec §12 已删掉三条老脚本的入口）。
package admin

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"feishu.local/console/internal/ks"
	"feishu.local/console/internal/store"
)

// Candidate 是挖掘产物里的一行（字段名与 tools/*.py 的输出一致）。
type Candidate struct {
	ID         string   `json:"id"`
	Name       string   `json:"name"`
	Text       string   `json:"text"`
	Kind       string   `json:"kind"`
	Expose     string   `json:"expose"`
	Status     string   `json:"status"`
	Bucket     string   `json:"bucket"`
	KSID       string   `json:"ks_id"`
	ValueScore *float64 `json:"value_score"`
	// SourceFile 是候选所在文件名（不进 JSON）。候选 id 只在单文件内唯一
	// （多篇文档都从 c-doc-<日期>-0001 开始编号）；client_ref 必须带文件，否则跨文件同 id
	// 的第二条会被 ImportItem 当成"已有"静默跳过（2026-12-17 待确认清空事故）。
	SourceFile string `json:"-"`
}

// LoadCandidates 读目录下所有 *.jsonl（按文件名排序，保证可复现）。
func LoadCandidates(dir string) ([]Candidate, []string, error) {
	paths, err := filepath.Glob(filepath.Join(dir, "*.jsonl"))
	if err != nil {
		return nil, nil, fmt.Errorf("展开候选目录：%w", err)
	}
	sort.Strings(paths)
	out := make([]Candidate, 0, 1024)
	for _, path := range paths {
		raw, err := os.ReadFile(path)
		if err != nil {
			return nil, nil, fmt.Errorf("读 %s：%w", path, err)
		}
		for index, line := range strings.Split(string(raw), "\n") {
			line = strings.TrimSpace(line)
			if line == "" {
				continue
			}
			var candidate Candidate
			if err := json.Unmarshal([]byte(line), &candidate); err != nil {
				return nil, nil, fmt.Errorf("%s 第 %d 行不是合法 JSON：%w", filepath.Base(path), index+1, err)
			}
			candidate.SourceFile = filepath.Base(path)
			if candidate.ID == "" {
				candidate.ID = fmt.Sprintf("row-%d", index+1)
			}
			out = append(out, candidate)
		}
	}
	return out, paths, nil
}

// Classify 把候选映射成四档之一：已共享的保持 shared，拒绝的保持 rejected，其余进待确认。
//
// 映射规则（spec §13 step 3）：status=accepted 且有 ks_id → shared；status=rejected → rejected；其余 pending。
func Classify(candidate Candidate) (state string, ksID string) {
	if candidate.Status == "accepted" && candidate.KSID != "" {
		return "shared", candidate.KSID
	}
	if candidate.Status == "rejected" {
		return "rejected", ""
	}
	return "pending", ""
}

// Repo 是导入需要的持久化能力（*store.Store 实现）。
type Repo interface {
	EnsurePerson(ctx context.Context, openID, name string, nowMS int64) error
	ImportItem(ctx context.Context, owner string, in store.DeviceItem, ksID string, nowMS int64) (*store.Item, bool, error)
}

// Stats 是导入结果；所有计数都要能对上（导入 + 跳过 + 非法 = 总数）。
type Stats struct {
	Total    int            `json:"total"`
	Created  int            `json:"created"`
	Existing int            `json:"existing"`
	Invalid  int            `json:"invalid"`
	ByState  map[string]int `json:"by_state"`
}

// Import 执行导入；dryRun 只统计不写库。
func Import(ctx context.Context, repo Repo, owner string, candidates []Candidate, dryRun bool, nowMS int64) (Stats, error) {
	stats := Stats{Total: len(candidates), ByState: map[string]int{}}
	if !dryRun {
		if err := repo.EnsurePerson(ctx, owner, "", nowMS); err != nil {
			return stats, err
		}
	}
	for _, candidate := range candidates {
		state, ksID := Classify(candidate)
		stats.ByState[state]++
		text := ks.Normalize(candidate.Text)
		untruncated := ks.NormalizeUntruncated(candidate.Text)
		if !validKind(candidate.Kind) || text == "" || runeLen(untruncated) > 500 || runeLen(candidate.Name) > 16 {
			stats.Invalid++
			continue
		}
		expose := candidate.Expose
		if expose != "say" && expose != "know" {
			expose = "say"
		}
		name := ks.Normalize(candidate.Name)
		if name == "" {
			name = truncateRunes(text, 12)
		}
		source, _ := json.Marshal(map[string]any{
			"candidate_id": candidate.ID,
			"source_file":  candidate.SourceFile,
			"bucket":       candidate.Bucket,
			"value_score":  candidate.ValueScore,
			"origin":       "candidate-import",
		})
		if dryRun {
			continue
		}
		ref := candidate.ID
		if candidate.SourceFile != "" {
			ref = candidate.SourceFile + "#" + candidate.ID
		}
		_, created, err := repo.ImportItem(ctx, owner, store.DeviceItem{
			ClientRef: "cand:" + ref, Kind: candidate.Kind, Expose: expose,
			Name: name, Text: text, TextHash: ks.TextHash(candidate.Text), State: state,
			SourceJSON: source, Origin: "import",
		}, ksID, nowMS)
		if err != nil {
			return stats, fmt.Errorf("导入 %s：%w", candidate.ID, err)
		}
		if created {
			stats.Created++
		} else {
			stats.Existing++
		}
	}
	return stats, nil
}

func validKind(kind string) bool {
	switch kind {
	case "principle", "style", "feedback", "fact", "pointer", "lesson":
		return true
	}
	return false
}

func runeLen(value string) int { return len([]rune(value)) }

func truncateRunes(value string, limit int) string {
	runes := []rune(value)
	if len(runes) <= limit {
		return value
	}
	return string(runes[:limit])
}
