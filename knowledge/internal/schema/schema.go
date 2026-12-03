// Package schema 定义 KS 的 PostgreSQL schema、版本迁移与启动自检
// （KS-SPEC.md §3、KS-IMPLEMENTATION.md §3、KS-RUNBOOK.md §1.3/§1.5）。
//
// 三条纪律：
//  1. DDL 与 KS-SPEC.md §3 **逐字一致**：ddlSQL 是那一段的原文，按 `;` 拆条执行；
//  2. 迁移只前进不后退；每一步单独事务，失败回滚并拒绝启动（不留半启动状态）；
//  3. 迁移期持 pg_advisory_lock，并要求 KS 已停（knowledge-admin --offline migrate）。
package schema

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/backup"
)

// Version 是当前二进制实现的 schema 版本（= KS-IMPLEMENTATION.md §3 的 SCHEMA）。
const Version = 1

// HashAlgo 是文本归一化算法版本（KS-SPEC.md §6.1），写进 ks_meta.hash_algo，
// `/healthz.hash_algo` 与写请求里的 `hash_algo` 都以此为准。
const HashAlgo = "nfkc-v1"

var (
	// ErrNewerSchema：库里的 schema 版本高于本二进制（旧代码不能跑在新 schema 上）。
	ErrNewerSchema = errors.New("schema 版本高于本二进制")
	// ErrNotMigrated：表不齐 / 版本不一致（没跑 migrate，或迁移没做完）。
	ErrNotMigrated = errors.New("schema 未初始化或版本不一致")
	// ErrIndexDrift：索引定义漂移（例如 teaching_scope_hash 少了 WHERE status='active'，
	// 会让所有创建返回 500）。
	ErrIndexDrift = errors.New("index definition drift")
	// ErrInconsistent：ks_meta 与 schema_migrations 两个"版本来源"互相矛盾。
	ErrInconsistent = errors.New("schema 版本记录不一致")
)

// ddlSQL 是 KS-SPEC.md §3 的 DDL 原文（不含开头那段"连接侧会话参数"注释——
// 那部分由 internal/db 通过 RuntimeParams 实现）。
const ddlSQL = `
CREATE TABLE IF NOT EXISTS ks_meta (
  key   text PRIMARY KEY,
  value text NOT NULL
);
-- 键：schema=1、rev=0（**语料版本**，仅语料写事务 +1）、hash_algo='nfkc-v1'、usage_rejected_total=0

CREATE TABLE IF NOT EXISTS teaching (
  id            text PRIMARY KEY,                       -- 'k-'+uuid4hex
  scope         text NOT NULL,                          -- v1 只有 'company'
  owner_open_id text NOT NULL,
  owner_name    text NOT NULL DEFAULT '',               -- 白名单姓名快照
  tenant_key    text NOT NULL DEFAULT '',
  kind          text NOT NULL CHECK (kind IN ('principle','style','feedback','fact','pointer','lesson')),
  expose        text NOT NULL CHECK (expose IN ('say','know')),
  name          text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 16),
  -- 注意：SPEC §3 原文是 BETWEEN 1 AND 500，但 §8.1 要求撤回满 90 天后把正文清成空串，
  -- 两者矛盾。这里放宽到 0（本文件唯一偏离 SPEC 的一行，已上报协调车道）。
  text          text NOT NULL CHECK (char_length(text) BETWEEN 0 AND 500),
  confidence    double precision NOT NULL DEFAULT 1.0 CHECK (confidence >= 0 AND confidence <= 1),
  status        text NOT NULL DEFAULT 'active',         -- active|revoked：**不加 CHECK**（留给将来 pending）
  text_hash     text NOT NULL,                          -- sha256(normalize(text))
  source_json   jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at_ms bigint NOT NULL,
  updated_at_ms bigint NOT NULL,
  revoked_at_ms bigint,
  purge_after_ms bigint,
  created_by    text NOT NULL DEFAULT ''
);

-- 部分唯一索引 = 去重 + 并发互斥（PG 16 实测：ON CONFLICT 目标可带 WHERE）
CREATE UNIQUE INDEX IF NOT EXISTS teaching_scope_hash ON teaching(scope, text_hash) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS teaching_scope_created ON teaching(scope, created_at_ms DESC);
CREATE INDEX IF NOT EXISTS teaching_purge ON teaching(purge_after_ms) WHERE status = 'revoked';

CREATE TABLE IF NOT EXISTS teaching_token (             -- 自建倒排；token=分词（不是身份 token）
  token       text NOT NULL,
  teaching_id text NOT NULL,
  PRIMARY KEY (token, teaching_id)
);
CREATE INDEX IF NOT EXISTS teaching_token_by_id ON teaching_token(teaching_id);

CREATE TABLE IF NOT EXISTS teaching_usage (
  origin        text NOT NULL,                          -- sha256(open_id|label)[:12]，KS 算
  event_ref     text NOT NULL,                          -- sha256(open_id|label|event_id)[:32]，客户端算
  teaching_id   text NOT NULL,
  phase         text NOT NULL,                          -- v1 只有 'injected'；在主键里（v1.1 加 answered 免迁移）
  actor_open_id text NOT NULL,
  used_at_ms    bigint NOT NULL,
  PRIMARY KEY (origin, event_ref, teaching_id, phase)
);
CREATE INDEX IF NOT EXISTS teaching_usage_by_teaching ON teaching_usage(teaching_id);         -- 孤岛/复用必需
CREATE INDEX IF NOT EXISTS teaching_usage_time ON teaching_usage(used_at_ms, actor_open_id);  -- purge + 活跃人数

CREATE TABLE IF NOT EXISTS teaching_audit (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  at_ms         bigint NOT NULL,
  origin        text NOT NULL,
  actor_open_id text NOT NULL,
  actor_name    text NOT NULL DEFAULT '',
  action        text NOT NULL,                           -- create|dedupe|revoke|purge
  target_id     text NOT NULL,
  detail_json   jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS audit_target ON teaching_audit(target_id, at_ms);

CREATE TABLE IF NOT EXISTS report_snapshot (
  day            date PRIMARY KEY,
  metrics_json   jsonb NOT NULL,
  computed_at_ms bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
  version    integer PRIMARY KEY,
  applied_at timestamptz NOT NULL DEFAULT now()
);
`

// ddl 是按 `;` 拆好的单条语句；SPEC §3 的 DDL 里没有含分号的字符串，拆分是安全的。
var ddl = splitStatements(ddlSQL)

// migrations 是"每个版本要执行的 DDL"。只允许前进：新增版本 = 新增一项，不改历史项。
var migrations = map[int][]string{
	1: ddl,
}

// seedMeta 是建库时要补齐的 ks_meta 键（KS-SPEC.md §3）。
// 用切片而不是 map：执行顺序必须确定。
var seedMeta = []struct{ Key, Value string }{
	{"rev", "0"},                  // 语料版本，仅语料写事务 +1
	{"hash_algo", HashAlgo},       // nfkc-v1
	{"usage_rejected_total", "0"}, // usage 里不可见 id 的累计数
}

// expectedTables / expectedIndexes 是启动自检的期望集合（顺序即报错顺序，保证可复现）。
var (
	expectedTables = []string{
		"ks_meta",
		"teaching",
		"teaching_token",
		"teaching_usage",
		"teaching_audit",
		"report_snapshot",
		"schema_migrations",
	}
	expectedIndexes = []string{
		"teaching_scope_hash",
		"teaching_scope_created",
		"teaching_purge",
		"teaching_token_by_id",
		"teaching_usage_by_teaching",
		"teaching_usage_time",
		"audit_target",
	}
)

// Migrate 建表 + 迁移 + 自检。backupDir 非空时，在**任何 DDL 之前**用 pg_dump -Fc 备份
// （新库没有东西可备份，直接跳过）。版本高于本二进制 → ErrNewerSchema（拒绝启动）。
func Migrate(ctx context.Context, pool *pgxpool.Pool, backupDir string) error {
	return migrate(ctx, pool, options{backupDir: backupDir})
}

type options struct {
	backupDir string
	// backup 覆盖默认的 pg_dump 实现（测试用）；nil 表示用 pg_dump。
	backup func(ctx context.Context) error
}

func migrate(ctx context.Context, pool *pgxpool.Pool, o options) (err error) {
	if pool == nil {
		return errors.New("连接池未初始化")
	}

	conn, err := pool.Acquire(ctx)
	if err != nil {
		return fmt.Errorf("获取迁移连接失败：%w", err)
	}
	defer conn.Release()

	// 0) 互斥：两个进程同时迁移会互相覆盖 schema_migrations
	if _, err := conn.Exec(ctx, `SELECT pg_advisory_lock(hashtext('ks_migrate'))`); err != nil {
		return fmt.Errorf("获取 pg_advisory_lock 失败：%w", err)
	}
	defer func() {
		// 解锁失败不算迁移失败：连接归还池里时锁也会释放，这里只求尽早释放
		unlockCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		_, _ = conn.Exec(unlockCtx, `SELECT pg_advisory_unlock(hashtext('ks_migrate'))`)
	}()

	// 1) 读当前版本：schema_migrations 的最高版本 与 ks_meta.schema 必须一致
	state, err := readState(ctx, conn)
	if err != nil {
		return err
	}
	if state.Version > Version {
		return fmt.Errorf("%w：库是 v%d，本二进制只支持到 v%d（回滚二进制或升级代码，别让旧代码写新 schema）",
			ErrNewerSchema, state.Version, Version)
	}

	// 2) 已是最新：只做自检，不做任何写操作
	if state.Version == Version {
		return verify(ctx, conn)
	}

	// 3) 需要迁移：先备份（新库没有东西可备份，跳过）
	if state.Version > 0 {
		if err := runBackup(ctx, pool, o); err != nil {
			return err
		}
	}

	for v := state.Version + 1; v <= Version; v++ {
		if err := applyVersion(ctx, conn, v); err != nil {
			return err
		}
	}

	// 4) 迁移完必须立刻自检：DDL 写错就在这里暴露，而不是等第一条请求
	return verify(ctx, conn)
}

// dbState 是"当前库里是什么版本"的判定结果。
type dbState struct {
	Version int // 0 = 全新的空库
	// HasMigrations / HasMeta 用来识别"两套版本记录只有一套"的破状态
	HasMigrations bool
	HasMeta       bool
	MetaSchema    int
	Applied       int
}

func readState(ctx context.Context, q querier) (dbState, error) {
	var st dbState

	if err := q.QueryRow(ctx, `SELECT to_regclass('schema_migrations') IS NOT NULL`).Scan(&st.HasMigrations); err != nil {
		return st, fmt.Errorf("检查 schema_migrations 是否存在失败：%w", err)
	}
	if err := q.QueryRow(ctx, `SELECT to_regclass('ks_meta') IS NOT NULL`).Scan(&st.HasMeta); err != nil {
		return st, fmt.Errorf("检查 ks_meta 是否存在失败：%w", err)
	}

	if st.HasMigrations {
		if err := q.QueryRow(ctx, `SELECT COALESCE(MAX(version), 0) FROM schema_migrations`).Scan(&st.Applied); err != nil {
			return st, fmt.Errorf("读 schema_migrations 最高版本失败：%w", err)
		}
	}
	if st.HasMeta {
		var raw string
		err := q.QueryRow(ctx, `SELECT value FROM ks_meta WHERE key = 'schema'`).Scan(&raw)
		switch {
		case errors.Is(err, pgx.ErrNoRows):
			st.MetaSchema = 0
		case err != nil:
			return st, fmt.Errorf("读 ks_meta.schema 失败：%w", err)
		default:
			n, convErr := strconv.Atoi(strings.TrimSpace(raw))
			if convErr != nil {
				return st, fmt.Errorf("ks_meta.schema = %q 不是整数", raw)
			}
			st.MetaSchema = n
		}
	}

	switch {
	case !st.HasMigrations && !st.HasMeta:
		st.Version = 0 // 全新空库
	case st.HasMigrations && st.HasMeta:
		if st.Applied != st.MetaSchema {
			return st, fmt.Errorf("%w：schema_migrations 最高版本 = %d，ks_meta.schema = %d（手工改过库？先查清再迁移）",
				ErrInconsistent, st.Applied, st.MetaSchema)
		}
		st.Version = st.Applied
	default:
		return st, fmt.Errorf("%w：schema_migrations 与 ks_meta 只有一套存在（迁移被中断过？）", ErrInconsistent)
	}
	return st, nil
}

// applyVersion 在一个事务里执行第 v 版迁移：DDL + schema_migrations + ks_meta。
// 失败即回滚并返回错误（调用方拒绝启动）。
func applyVersion(ctx context.Context, conn *pgxpool.Conn, v int) error {
	stmts, ok := migrations[v]
	if !ok {
		return fmt.Errorf("缺少 schema 第 %d 版的迁移脚本", v)
	}

	tx, err := conn.BeginTx(ctx, pgx.TxOptions{})
	if err != nil {
		return fmt.Errorf("BEGIN（第 %d 版迁移）失败：%w", v, err)
	}
	rolledBack := false
	defer func() {
		if !rolledBack {
			_ = tx.Rollback(context.WithoutCancel(ctx))
		}
	}()

	for i, stmt := range stmts {
		if _, err := tx.Exec(ctx, stmt); err != nil {
			return fmt.Errorf("执行第 %d 版第 %d 条 DDL 失败：%w", v, i+1, err)
		}
	}

	// 版本记录（两个来源同时写，保持一致）
	if _, err := tx.Exec(ctx,
		`INSERT INTO schema_migrations(version) VALUES ($1) ON CONFLICT (version) DO NOTHING`, v); err != nil {
		return fmt.Errorf("写 schema_migrations 失败：%w", err)
	}
	if _, err := tx.Exec(ctx,
		`INSERT INTO ks_meta(key, value) VALUES ('schema', $1)
		 ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value`, strconv.Itoa(v)); err != nil {
		return fmt.Errorf("写 ks_meta.schema 失败：%w", err)
	}
	for _, kv := range seedMeta {
		if _, err := tx.Exec(ctx,
			`INSERT INTO ks_meta(key, value) VALUES ($1, $2) ON CONFLICT (key) DO NOTHING`, kv.Key, kv.Value); err != nil {
			return fmt.Errorf("写 ks_meta.%s 失败：%w", kv.Key, err)
		}
	}

	if err := tx.Commit(ctx); err != nil {
		return fmt.Errorf("COMMIT（第 %d 版迁移）失败：%w", v, err)
	}
	rolledBack = true // 已提交，defer 不再回滚
	return nil
}

// Verify 是启动自检（KS-SPEC.md §3/§5.4、§10"索引漂移自检"）：
// 表齐全、两个版本来源都等于 Version、索引齐全且 teaching_scope_hash 仍是
// `WHERE status = 'active'` 的部分唯一索引。任何一项不符都返回错误，调用方必须拒绝启动。
func Verify(ctx context.Context, pool *pgxpool.Pool) error {
	if pool == nil {
		return errors.New("连接池未初始化")
	}
	return verify(ctx, pool)
}

func verify(ctx context.Context, q querier) error {
	// 1) 表齐全
	missingTables := make([]string, 0, 2)
	for _, table := range expectedTables {
		var exists bool
		if err := q.QueryRow(ctx, `SELECT to_regclass($1) IS NOT NULL`, table).Scan(&exists); err != nil {
			return fmt.Errorf("检查表 %s 失败：%w", table, err)
		}
		if !exists {
			missingTables = append(missingTables, table)
		}
	}
	if len(missingTables) > 0 {
		return fmt.Errorf("%w：缺少表 %s（先跑 knowledge-admin --offline migrate；见 KS-RUNBOOK.md §1.3/§1.5）",
			ErrNotMigrated, strings.Join(missingTables, ", "))
	}

	// 2) 版本：库里的版本必须正好是 Version
	st, err := readState(ctx, q)
	if err != nil {
		return err
	}
	if st.Version > Version {
		return fmt.Errorf("%w：库是 v%d，本二进制只支持到 v%d", ErrNewerSchema, st.Version, Version)
	}
	if st.Version != Version {
		return fmt.Errorf("%w：库是 v%d，本二进制是 v%d", ErrNotMigrated, st.Version, Version)
	}

	// 3) 索引齐全，且关键部分唯一索引的谓词没被改动
	missingIndexes := make([]string, 0, 2)
	for _, idx := range expectedIndexes {
		def, err := indexDef(ctx, q, idx)
		switch {
		case errors.Is(err, pgx.ErrNoRows):
			missingIndexes = append(missingIndexes, idx)
		case err != nil:
			return fmt.Errorf("读索引 %s 定义失败：%w", idx, err)
		default:
			if idx == "teaching_scope_hash" {
				if err := checkScopeHashIndex(def); err != nil {
					return err
				}
			}
		}
	}
	if len(missingIndexes) > 0 {
		return fmt.Errorf("%w：缺少索引 %s（别手工删索引，用 knowledge-admin --offline migrate 重建）",
			ErrIndexDrift, strings.Join(missingIndexes, ", "))
	}

	return nil
}

// checkScopeHashIndex 校验部分唯一索引的谓词。
// 漂移的后果是**所有创建都 500**（ON CONFLICT(scope,text_hash) WHERE status='active' 找不到目标索引），
// 所以这里必须 fail closed（KS-SPEC.md §5.4）。
func checkScopeHashIndex(def string) error {
	norm := normalizeIndexDef(def)
	if !strings.Contains(norm, "createuniqueindex") || !strings.Contains(norm, "status='active'") {
		return fmt.Errorf("%w：teaching_scope_hash 必须仍是 `CREATE UNIQUE INDEX ... WHERE status = 'active'`，"+
			"实际定义：%s（漂移会让所有创建返回 500）", ErrIndexDrift, def)
	}
	return nil
}

// normalizeIndexDef 抹平引号、::text 强转与空白差异，只留语义。
func normalizeIndexDef(def string) string {
	s := strings.ToLower(def)
	s = strings.ReplaceAll(s, "::text", "")
	s = strings.ReplaceAll(s, `"`, "")
	s = strings.ReplaceAll(s, " ", "")
	s = strings.ReplaceAll(s, "\t", "")
	s = strings.ReplaceAll(s, "\n", "")
	return s
}

// querier 是 Verify/readState 需要的最小能力：*pgxpool.Pool 与 *pgxpool.Conn 都满足。
type querier interface {
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}

func indexDef(ctx context.Context, q querier, name string) (string, error) {
	var def string
	err := q.QueryRow(ctx,
		`SELECT indexdef FROM pg_indexes
		  WHERE indexname = $1 AND schemaname = ANY (current_schemas(false))`, name).Scan(&def)
	return def, err
}

// runBackup 执行迁移前备份：优先用注入的实现（测试），否则 pg_dump -Fc 到 backupDir。
func runBackup(ctx context.Context, pool *pgxpool.Pool, o options) error {
	if o.backup != nil {
		if err := o.backup(ctx); err != nil {
			return fmt.Errorf("迁移前备份失败（拒绝继续迁移）：%w", err)
		}
		return nil
	}
	if o.backupDir == "" {
		return errors.New("迁移前备份失败（拒绝继续迁移）：backupDir 为空（KS_BACKUP_DIR 必须配置）")
	}
	if err := pgDump(ctx, pool, o.backupDir); err != nil {
		return fmt.Errorf("迁移前备份失败（拒绝继续迁移）：%w", err)
	}
	return nil
}

// pgDump 用 pg_dump -Fc 打一份一致性快照（实现在 internal/backup，参数只有一处）。
func pgDump(ctx context.Context, pool *pgxpool.Pool, dir string) error {
	_, err := backup.Dump(ctx, pool, backup.Options{Dir: dir, Prefix: "ks-migrate"})
	return err
}

func splitStatements(sql string) []string {
	parts := strings.Split(sql, ";")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}
