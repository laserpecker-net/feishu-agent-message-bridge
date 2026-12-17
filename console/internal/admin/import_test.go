package admin

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"feishu.local/console/internal/store"
)

type fakeRepo struct {
	created  int
	existing int
	persons  int
	seen     map[string]bool
	refs     []string
}

func (f *fakeRepo) EnsurePerson(_ context.Context, _, _ string, _ int64) error {
	f.persons++
	return nil
}

func (f *fakeRepo) ImportItem(_ context.Context, _ string, in store.DeviceItem, _ string, _ int64) (*store.Item, bool, error) {
	f.refs = append(f.refs, in.ClientRef)
	if f.seen == nil {
		f.seen = map[string]bool{}
	}
	if f.seen[in.ClientRef] {
		f.existing++
		return &store.Item{ID: "x"}, false, nil
	}
	f.seen[in.ClientRef] = true
	f.created++
	return &store.Item{ID: "x"}, true, nil
}

func writeCandidates(t *testing.T, dir string) {
	t.Helper()
	first := `{"id":"c-1","name":"已共享的","text":"正文一","kind":"fact","expose":"say","status":"accepted","ks_id":"k-1","bucket":"backlog"}` + "\n"
	second := `{"id":"c-2","name":"待确认的","text":"正文二","kind":"fact","expose":"know","status":"pending","bucket":"recommended"}` + "\n"
	third := `{"id":"c-3","name":"被拒的","text":"正文三","kind":"fact","expose":"say","status":"rejected"}` + "\n"
	bad := `{"id":"c-4","name":"坏类型","text":"正文四","kind":"whatever","expose":"say","status":"pending"}` + "\n"
	if err := os.WriteFile(filepath.Join(dir, "a.jsonl"), []byte(first+second), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "b.jsonl"), []byte(third+bad), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestLoadAndClassify(t *testing.T) {
	dir := t.TempDir()
	writeCandidates(t, dir)
	candidates, paths, err := LoadCandidates(dir)
	if err != nil {
		t.Fatalf("LoadCandidates：%v", err)
	}
	if len(paths) != 2 || len(candidates) != 4 {
		t.Fatalf("读到的文件/行数不对：%d %d", len(paths), len(candidates))
	}
	cases := map[string]string{"c-1": "shared", "c-2": "pending", "c-3": "rejected", "c-4": "pending"}
	for _, candidate := range candidates {
		state, _ := Classify(candidate)
		if state != cases[candidate.ID] {
			t.Fatalf("%s 应映射成 %s，得到 %s", candidate.ID, cases[candidate.ID], state)
		}
	}
}

func TestImportCountsAreConsistent(t *testing.T) {
	dir := t.TempDir()
	writeCandidates(t, dir)
	candidates, _, err := LoadCandidates(dir)
	if err != nil {
		t.Fatal(err)
	}
	repo := &fakeRepo{}
	stats, err := Import(context.Background(), repo, "ou_a", candidates, false, 1000)
	if err != nil {
		t.Fatalf("Import：%v", err)
	}
	if stats.Total != 4 || stats.Created != 3 || stats.Invalid != 1 || stats.Existing != 0 {
		t.Fatalf("计数不对：%+v", stats)
	}
	if stats.Created+stats.Existing+stats.Invalid != stats.Total {
		t.Fatalf("计数对不上：%+v", stats)
	}
	if stats.ByState["shared"] != 1 || stats.ByState["pending"] != 2 || stats.ByState["rejected"] != 1 {
		t.Fatalf("分档不对：%+v", stats.ByState)
	}
}

func TestImportIsIdempotent(t *testing.T) {
	dir := t.TempDir()
	writeCandidates(t, dir)
	candidates, _, _ := LoadCandidates(dir)
	repo := &fakeRepo{}
	if _, err := Import(context.Background(), repo, "ou_a", candidates, false, 1000); err != nil {
		t.Fatal(err)
	}
	stats, err := Import(context.Background(), repo, "ou_a", candidates, false, 2000)
	if err != nil {
		t.Fatal(err)
	}
	if stats.Created != 0 || stats.Existing != 3 {
		t.Fatalf("重复导入不该新增：%+v", stats)
	}
}

func TestDryRunWritesNothing(t *testing.T) {
	dir := t.TempDir()
	writeCandidates(t, dir)
	candidates, _, _ := LoadCandidates(dir)
	repo := &fakeRepo{}
	stats, err := Import(context.Background(), repo, "ou_a", candidates, true, 1000)
	if err != nil {
		t.Fatal(err)
	}
	if repo.created != 0 || repo.persons != 0 {
		t.Fatalf("dry-run 不许写库：created=%d persons=%d", repo.created, repo.persons)
	}
	if stats.Total != 4 || stats.Created != 0 {
		t.Fatalf("dry-run 统计不对：%+v", stats)
	}
}

func TestSameCandidateIDInDifferentFilesIsNotDropped(t *testing.T) {
	// 每篇文档都从 c-doc-<日期>-0001 开始编号；跨文件同 id 是常态。
	// 修复前 client_ref 只用 candidate.ID，后一篇的候选会被当成"已有"静默丢掉（2026-12-17）。
	dir := t.TempDir()
	first := `{"id":"c-doc-1","name":"第一篇","text":"第一篇正文","kind":"fact","expose":"say","status":"accepted","ks_id":"k-1","bucket":"accepted"}` + "\n"
	second := `{"id":"c-doc-1","name":"第二篇","text":"第二篇正文","kind":"fact","expose":"know","status":"pending","bucket":"recommended"}` + "\n"
	if err := os.WriteFile(filepath.Join(dir, "a.jsonl"), []byte(first), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "b.jsonl"), []byte(second), 0o600); err != nil {
		t.Fatal(err)
	}
	candidates, _, err := LoadCandidates(dir)
	if err != nil {
		t.Fatal(err)
	}
	repo := &fakeRepo{}
	stats, err := Import(context.Background(), repo, "ou_a", candidates, false, 1000)
	if err != nil {
		t.Fatalf("Import：%v", err)
	}
	if stats.Created != 2 || stats.Existing != 0 || stats.ByState["shared"] != 1 || stats.ByState["pending"] != 1 {
		t.Fatalf("跨文件同 id 的两个候选都应导入：stats=%+v refs=%v", stats, repo.refs)
	}
	if len(repo.refs) != 2 || repo.refs[0] == repo.refs[1] {
		t.Fatalf("client_ref 必须带文件名才唯一：%v", repo.refs)
	}
	// 行内缺 id 时也要按文件+行号可区分。
	dir2 := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir2, "a.jsonl"), []byte(`{"name":"A","text":"甲","kind":"fact","expose":"say","status":"pending"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir2, "b.jsonl"), []byte(`{"name":"B","text":"乙","kind":"fact","expose":"say","status":"pending"}`+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	more, _, _ := LoadCandidates(dir2)
	repo2 := &fakeRepo{}
	if stats, err := Import(context.Background(), repo2, "ou_a", more, false, 1000); err != nil || stats.Created != 2 {
		t.Fatalf("缺 id 的行也必须各自保留：stats=%+v err=%v", stats, err)
	}
}
