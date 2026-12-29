// Package schema 是 PG 库 kb 的结构定义与迁移入口。
//
// 与 KS 同一做法：迁移内嵌在二进制里、启动时幂等执行；**不做 down migration**，
// 启动时版本高于本二进制就拒绝启动。跨版本回退要恢复匹配的升级前数据库快照。
package schema

import (
	"context"
	"fmt"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Version 是当前二进制理解的 schema 版本。
const Version = 2

const ddlV1 = `
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    integer PRIMARY KEY,
    applied_ms bigint  NOT NULL
);

CREATE TABLE IF NOT EXISTS person (
    open_id       text PRIMARY KEY,
    name          text   NOT NULL DEFAULT '',
    created_ms    bigint NOT NULL,
    last_login_ms bigint
);

CREATE TABLE IF NOT EXISTS machine (
    open_id      text    NOT NULL REFERENCES person(open_id),
    label        text    NOT NULL,
    name         text    NOT NULL DEFAULT '',
    status       text    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    capabilities text[]  NOT NULL DEFAULT '{}',
    last_sync_ms bigint,
    last_rev     bigint  NOT NULL DEFAULT 0,
    PRIMARY KEY (open_id, label)
);

CREATE TABLE IF NOT EXISTS item (
    id            uuid PRIMARY KEY,
    owner_open_id text   NOT NULL REFERENCES person(open_id),
    rev           bigint NOT NULL,
    kind          text   NOT NULL CHECK (kind IN ('principle', 'style', 'feedback', 'fact', 'pointer', 'lesson')),
    expose        text   NOT NULL CHECK (expose IN ('say', 'know')),
    name          text   NOT NULL,
    text          text   NOT NULL,
    text_hash     text   NOT NULL,
    state         text   NOT NULL CHECK (state IN ('pending', 'private', 'shared', 'rejected')),
    source_json   jsonb  NOT NULL DEFAULT '{}'::jsonb,
    origin        text   NOT NULL DEFAULT '',
    client_ref    text,
    bucket        text,
    value_score   double precision,
    created_ms    bigint NOT NULL,
    updated_ms    bigint NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS item_owner_hash_active
    ON item (owner_open_id, text_hash) WHERE state <> 'rejected';
CREATE INDEX IF NOT EXISTS item_owner_rev ON item (owner_open_id, rev);
CREATE INDEX IF NOT EXISTS item_owner_state_rev ON item (owner_open_id, state, rev DESC);

CREATE TABLE IF NOT EXISTS owner_rev (
    open_id text PRIMARY KEY REFERENCES person(open_id),
    rev     bigint NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS decision (
    id            uuid PRIMARY KEY,
    item_id       uuid   NOT NULL REFERENCES item(id),
    actor_open_id text   NOT NULL,
    action        text   NOT NULL,
    before_state  text   NOT NULL,
    after_state   text   NOT NULL,
    note          text   NOT NULL DEFAULT '',
    at_ms         bigint NOT NULL,
    req_id        text   NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS decision_item ON decision (item_id, at_ms);

CREATE TABLE IF NOT EXISTS ks_link (
    item_id      uuid PRIMARY KEY REFERENCES item(id) ON DELETE CASCADE,
    ks_id        text,
    ks_state     text    NOT NULL DEFAULT 'pending' CHECK (ks_state IN ('pending', 'ok', 'failed')),
    shared_at_ms bigint,
    last_error   text    NOT NULL DEFAULT '',
    attempts     integer NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ks_outbox (
    id           uuid PRIMARY KEY,
    item_id      uuid   NOT NULL REFERENCES item(id),
    op           text   NOT NULL CHECK (op IN ('share', 'revoke')),
    payload_json jsonb  NOT NULL DEFAULT '{}'::jsonb,
    attempts     integer NOT NULL DEFAULT 0,
    next_at_ms   bigint NOT NULL,
    last_error   text   NOT NULL DEFAULT '',
    created_ms   bigint NOT NULL
);
CREATE INDEX IF NOT EXISTS ks_outbox_due ON ks_outbox (next_at_ms);

CREATE TABLE IF NOT EXISTS task (
    id             uuid PRIMARY KEY,
    owner_open_id  text   NOT NULL REFERENCES person(open_id),
    url            text   NOT NULL,
    url_kind       text   NOT NULL CHECK (url_kind IN ('feishu_doc', 'web')),
    title          text   NOT NULL DEFAULT '',
    state          text   NOT NULL CHECK (state IN ('queued', 'waiting_machine', 'running', 'done', 'failed', 'cancelled')),
    machine_label  text   NOT NULL DEFAULT '',
    batch_key      text   NOT NULL,
    submitted_ms   bigint NOT NULL,
    started_ms     bigint,
    finished_ms    bigint,
    item_count     integer NOT NULL DEFAULT 0,
    error          text   NOT NULL DEFAULT '',
    parent_task_id uuid REFERENCES task(id)
);
CREATE INDEX IF NOT EXISTS task_owner_state ON task (owner_open_id, state, submitted_ms DESC);
CREATE INDEX IF NOT EXISTS task_batch ON task (owner_open_id, batch_key);

CREATE TABLE IF NOT EXISTS task_event (
    id      bigserial PRIMARY KEY,
    task_id uuid   NOT NULL REFERENCES task(id),
    at_ms   bigint NOT NULL,
    kind    text   NOT NULL,
    detail  text   NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS task_event_task ON task_event (task_id, at_ms);

CREATE TABLE IF NOT EXISTS session (
    id         text PRIMARY KEY,
    open_id    text   NOT NULL REFERENCES person(open_id),
    created_ms bigint NOT NULL,
    expires_ms bigint NOT NULL,
    ua         text   NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS oauth_state (
    state      text PRIMARY KEY,
    verifier   text   NOT NULL,
    next_url   text   NOT NULL DEFAULT '',
    expires_ms bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_log (
    open_id   text   NOT NULL,
    label     text   NOT NULL,
    at_ms     bigint NOT NULL,
    after_rev bigint NOT NULL,
    got_n     integer NOT NULL,
    lag_ms    bigint NOT NULL
);
CREATE INDEX IF NOT EXISTS sync_log_machine ON sync_log (open_id, label, at_ms DESC);
`

// ddlV2 把"投递中"与"远端已生效"分开记录：claimed_at_ms 标记在途行，
// ks_state 增加 revoking（已要求撤回、但远端可能还在）。
const ddlV2 = `
ALTER TABLE ks_outbox ADD COLUMN IF NOT EXISTS claimed_at_ms bigint;

ALTER TABLE ks_link DROP CONSTRAINT IF EXISTS ks_link_ks_state_check;
ALTER TABLE ks_link ADD CONSTRAINT ks_link_ks_state_check
    CHECK (ks_state IN ('pending', 'ok', 'failed', 'revoking'));

-- 每个 item 同一时刻只投递最早的一条意图；索引让"取队头"不必全表排序。
CREATE INDEX IF NOT EXISTS ks_outbox_item_order ON ks_outbox (item_id, created_ms, id);
`

// Migrate 在一个事务里建表并落版本；重复执行安全。
func Migrate(ctx context.Context, pool *pgxpool.Pool) error {
	current, err := currentVersion(ctx, pool)
	if err != nil {
		return err
	}
	if current > Version {
		return fmt.Errorf("schema 版本 %d 高于本二进制支持的 %d：拒绝启动（先升级二进制，不要回滚 schema）", current, Version)
	}
	if current == Version {
		return nil
	}
	tx, err := pool.Begin(ctx)
	if err != nil {
		return fmt.Errorf("开启迁移事务：%w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()
	if _, err := tx.Exec(ctx, ddlV1); err != nil {
		return fmt.Errorf("执行 DDL：%w", err)
	}
	if _, err := tx.Exec(ctx, ddlV2); err != nil {
		return fmt.Errorf("执行 DDL v2：%w", err)
	}
	if _, err := tx.Exec(ctx,
		`INSERT INTO schema_migrations (version, applied_ms) VALUES ($1, $2)
		 ON CONFLICT (version) DO NOTHING`, Version, nowMS()); err != nil {
		return fmt.Errorf("记录 schema 版本：%w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return fmt.Errorf("提交迁移事务：%w", err)
	}
	return nil
}

func currentVersion(ctx context.Context, pool *pgxpool.Pool) (int, error) {
	if _, err := pool.Exec(ctx, `CREATE TABLE IF NOT EXISTS schema_migrations (
        version integer PRIMARY KEY, applied_ms bigint NOT NULL)`); err != nil {
		return 0, fmt.Errorf("确保 schema_migrations 存在：%w", err)
	}
	var version int
	err := pool.QueryRow(ctx, `SELECT COALESCE(MAX(version), 0) FROM schema_migrations`).Scan(&version)
	if err != nil && err != pgx.ErrNoRows {
		return 0, fmt.Errorf("读 schema 版本：%w", err)
	}
	return version, nil
}
