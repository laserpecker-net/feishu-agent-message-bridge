package db_test

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/config"
	"feishu.local/knowledge/internal/db"
)

// Postgres 侧的测试一律靠 TEST_DSN 显式开启；没有 DB 时 skip 并写清怎么起。
const skipReason = "未设置 TEST_DSN：跳过需要 PostgreSQL 的测试。" +
	"起本地库：docker run -d --name ksdev-pg -e POSTGRES_PASSWORD=dev -p 55440:5432 postgres:16-alpine；" +
	"然后 export TEST_DSN='postgres://postgres:dev@127.0.0.1:55440/postgres?sslmode=disable'"

func testPool(t *testing.T, maxConns int) *pgxpool.Pool {
	t.Helper()
	dsn := os.Getenv("TEST_DSN")
	if dsn == "" {
		t.Skip(skipReason)
	}
	pool, err := db.Open(config.Config{DBDSN: dsn, DBMaxConns: maxConns})
	if err != nil {
		t.Fatalf("Open 失败：%v", err)
	}
	t.Cleanup(pool.Close)

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := db.Ping(ctx, pool); err != nil {
		t.Skipf("TEST_DSN 指向的 PG 不可用（%v）：跳过", err)
	}
	return pool
}

// ensureProbeTable 建一张专用小表并清理干净，避免测试互相残留。
func ensureProbeTable(t *testing.T, pool *pgxpool.Pool) {
	t.Helper()
	ctx := context.Background()
	if _, err := pool.Exec(ctx, `CREATE TABLE IF NOT EXISTS db_tx_probe (
		id   integer PRIMARY KEY,
		note text NOT NULL DEFAULT ''
	)`); err != nil {
		t.Fatalf("建测试表失败：%v", err)
	}
	if _, err := pool.Exec(ctx, `TRUNCATE db_tx_probe`); err != nil {
		t.Fatalf("清空测试表失败：%v", err)
	}
	t.Cleanup(func() {
		_, _ = pool.Exec(context.Background(), `DROP TABLE IF EXISTS db_tx_probe`)
	})
}

func countProbe(t *testing.T, pool *pgxpool.Pool) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(context.Background(), `SELECT count(*) FROM db_tx_probe`).Scan(&n); err != nil {
		t.Fatalf("统计测试表失败：%v", err)
	}
	return n
}

func TestOpenAndPing(t *testing.T) {
	pool := testPool(t, 4)
	if err := db.Ping(context.Background(), pool); err != nil {
		t.Fatalf("Ping 失败：%v", err)
	}
	if got := pool.Config().MaxConns; got != 4 {
		t.Errorf("MaxConns = %d，期望 4（KS_DB_MAX_CONNS）", got)
	}
}

func TestPingNilOrClosedPool(t *testing.T) {
	if err := db.Ping(context.Background(), nil); err == nil {
		t.Error("nil 连接池 Ping 应返回错误")
	}

	pool := testPool(t, 1)
	pool.Close()
	if err := db.Ping(context.Background(), pool); err == nil {
		t.Error("已关闭的连接池 Ping 应返回错误")
	}
}

// 会话参数必须真的落在每条池内连接上（KS-IMPLEMENTATION.md §2）。
func TestSessionParamsApplied(t *testing.T) {
	pool := testPool(t, 2)

	checks := map[string]string{
		"statement_timeout":                   db.StatementTimeout,
		"lock_timeout":                        db.LockTimeout,
		"idle_in_transaction_session_timeout": db.IdleInTxTimeout,
		"application_name":                    db.ApplicationName,
		// 通用计划会在检索 SQL 上退化（I-03 实测 −30%），必须连接级强制自定义计划
		"plan_cache_mode": db.PlanCacheMode,
	}
	for param, want := range checks {
		var got string
		if err := pool.QueryRow(context.Background(), `SHOW `+param).Scan(&got); err != nil {
			t.Fatalf("SHOW %s 失败：%v", param, err)
		}
		if got != want {
			t.Errorf("SHOW %s = %q，期望 %q（要求每条池内连接都带会话参数）", param, got, want)
		}
	}
}

// 连接池上限：拿满 MaxConns 后，下一次 Acquire 必须阻塞到 ctx 超时。
func TestPoolHonoursMaxConns(t *testing.T) {
	pool := testPool(t, 2)
	ctx := context.Background()

	c1, err := pool.Acquire(ctx)
	if err != nil {
		t.Fatalf("第 1 次 Acquire 失败：%v", err)
	}
	defer c1.Release()
	c2, err := pool.Acquire(ctx)
	if err != nil {
		t.Fatalf("第 2 次 Acquire 失败：%v", err)
	}
	defer c2.Release()

	waitCtx, cancel := context.WithTimeout(ctx, 150*time.Millisecond)
	defer cancel()
	if c3, err := pool.Acquire(waitCtx); err == nil {
		c3.Release()
		t.Fatalf("MaxConns=2 时第 3 次 Acquire 应阻塞超时，却拿到了连接")
	}
}

// statement_timeout 必须真的生效：超时被 PG 取消（SQLSTATE 57014），而不是无限占着连接。
func TestStatementTimeoutEnforced(t *testing.T) {
	pool := testPool(t, 1)
	ctx := context.Background()

	conn, err := pool.Acquire(ctx)
	if err != nil {
		t.Fatalf("Acquire 失败：%v", err)
	}
	defer conn.Release()

	// 用更短的会话超时把这条路径测快（池默认 10s，见 TestSessionParamsApplied）
	if _, err := conn.Exec(ctx, `SET statement_timeout = '50ms'`); err != nil {
		t.Fatalf("SET statement_timeout 失败：%v", err)
	}
	_, err = conn.Exec(ctx, `SELECT pg_sleep(1)`)
	if err == nil {
		t.Fatal("pg_sleep(1) 在 statement_timeout=50ms 下应当被取消，却成功了")
	}
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != "57014" {
		t.Fatalf("期望 SQLSTATE 57014（query_canceled），实际：%v", err)
	}
}

func TestTxCommit(t *testing.T) {
	pool := testPool(t, 2)
	ensureProbeTable(t, pool)

	if err := db.Tx(context.Background(), pool, func(tx pgx.Tx) error {
		_, err := tx.Exec(context.Background(), `INSERT INTO db_tx_probe(id, note) VALUES (1, 'committed')`)
		return err
	}); err != nil {
		t.Fatalf("Tx 失败：%v", err)
	}
	if got := countProbe(t, pool); got != 1 {
		t.Fatalf("提交后行数 = %d，期望 1", got)
	}
}

func TestTxRollbackOnError(t *testing.T) {
	pool := testPool(t, 2)
	ensureProbeTable(t, pool)

	sentinel := errors.New("业务失败")
	err := db.Tx(context.Background(), pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(context.Background(), `INSERT INTO db_tx_probe(id, note) VALUES (2, 'rolled back')`); err != nil {
			return err
		}
		return sentinel
	})
	if !errors.Is(err, sentinel) {
		t.Fatalf("Tx 应把 fn 的错误原样返回，实际：%v", err)
	}
	if got := countProbe(t, pool); got != 0 {
		t.Fatalf("回滚后行数 = %d，期望 0", got)
	}
}

// fn 里 panic 也必须回滚，然后把 panic 继续抛出去（不能吞掉、也不能留个挂着事务的连接）。
func TestTxRollbackOnPanic(t *testing.T) {
	pool := testPool(t, 2)
	ensureProbeTable(t, pool)

	func() {
		defer func() {
			if r := recover(); r == nil {
				t.Fatal("panic 应当继续向上抛")
			}
		}()
		_ = db.Tx(context.Background(), pool, func(tx pgx.Tx) error {
			if _, err := tx.Exec(context.Background(), `INSERT INTO db_tx_probe(id, note) VALUES (3, 'panic')`); err != nil {
				t.Errorf("插入失败：%v", err)
			}
			panic("boom")
		})
	}()

	if got := countProbe(t, pool); got != 0 {
		t.Fatalf("panic 后行数 = %d，期望 0", got)
	}
}

func TestTxReadOnlyAllowsSelectAndRejectsWrite(t *testing.T) {
	pool := testPool(t, 2)
	ensureProbeTable(t, pool)

	// 只读事务里读没问题
	if err := db.TxReadOnly(context.Background(), pool, func(tx pgx.Tx) error {
		var one int
		return tx.QueryRow(context.Background(), `SELECT 1`).Scan(&one)
	}); err != nil {
		t.Fatalf("只读事务里 SELECT 应成功：%v", err)
	}

	// 只读事务里写必须被 PG 拒绝（SQLSTATE 25006 read_only_sql_transaction）
	err := db.TxReadOnly(context.Background(), pool, func(tx pgx.Tx) error {
		_, err := tx.Exec(context.Background(), `INSERT INTO db_tx_probe(id, note) VALUES (4, 'nope')`)
		return err
	})
	if err == nil {
		t.Fatal("只读事务里 INSERT 应当报错")
	}
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != "25006" {
		t.Fatalf("期望 SQLSTATE 25006（read_only_sql_transaction），实际：%v", err)
	}
	if got := countProbe(t, pool); got != 0 {
		t.Fatalf("只读事务不应写入任何行，实际 %d 行", got)
	}
}

func TestTxNilPool(t *testing.T) {
	err := db.Tx(context.Background(), nil, func(pgx.Tx) error { return nil })
	if err == nil || !strings.Contains(err.Error(), "未初始化") {
		t.Fatalf("nil 连接池应返回明确错误，实际：%v", err)
	}
	if err := db.TxReadOnly(context.Background(), nil, func(pgx.Tx) error { return nil }); err == nil {
		t.Fatal("nil 连接池 TxReadOnly 应返回错误")
	}
}
