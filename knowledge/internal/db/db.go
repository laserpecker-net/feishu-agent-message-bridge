// Package db 提供 pgxpool 连接池与事务助手（KS-IMPLEMENTATION.md §2）。
//
// 要点：
//   - 没有"单写连接"：PG 用 MVCC + 行锁，写并发由 ON CONFLICT 与事务保证；
//   - 会话参数（statement_timeout / lock_timeout / idle_in_transaction_session_timeout）
//     设在连接配置里，保证**每条池内连接**都带着超时，不靠调用方记得 SET；
//   - 驱动只有 pgx/v5（纯 Go），因此 CGO_ENABLED=0 可静态编译。
package db

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/config"
)

// 会话参数与池参数（KS-IMPLEMENTATION.md §2、KS-RUNBOOK.md §1.3）。
const (
	StatementTimeout = "10s"
	LockTimeout      = "3s"
	IdleInTxTimeout  = "30s"
	ApplicationName  = "ks"
	MinConns         = 1
	MaxConnLifetime  = 30 * time.Minute
	defaultMaxConns  = config.DefaultDBMaxConns

	// PlanCacheMode 让 PG 对参数化查询**每次都重新规划**（不用通用计划）。
	//
	// 为什么：检索的候选查询是"两表 JOIN + token = ANY($1) + GROUP BY + ORDER BY hits DESC
	// LIMIT 5000"这种形状。走通用计划（generic plan）时 PG 会低估匹配行数、退化成
	// 嵌套循环（teaching 外层循环 × teaching_token 探测）；自定义计划能按实际 token 数选中
	// HashAggregate/HashJoin。I-03 实测（docs/acceptance/bench.md）：pg_stat_statements 里同一
	// SQL 通用计划均值 8.95 ms、自定义计划 1.2 ms，库级 force_custom_plan 后单条 retrieve
	// p50 26.7 → 18.6 ms（−30%）。
	//
	// 代价：每条语句多一次规划（KS 的 SQL 都是短语句、常量文本，规划开销远小于误选计划的代价）；
	// 这是**连接级**参数，池里每条连接建连后都带着它，不依赖调用方记得 SET。
	PlanCacheMode      = "force_custom_plan"
	planCacheModeParam = "plan_cache_mode"
)

// Open 建立连接池。**不在这里 Ping**：pgxpool 是惰性的，连接可用性由调用方用 Ping
// 判定——PG 挂掉时 `/healthz` 要能回 `db_ok:false` 且进程继续活着（KS-SPEC.md §5.1/§9）。
func Open(cfg config.Config) (*pgxpool.Pool, error) {
	return OpenWithTracer(cfg, nil)
}

// OpenWithTracer 与 Open 相同，但可挂 pgx tracer（测试用它数 SQL 条数、排查 N+1）。
// 生产传 nil；tracer 是 pgx 的原生扩展点，不改变任何执行语义。
func OpenWithTracer(cfg config.Config, tracer pgx.QueryTracer) (*pgxpool.Pool, error) {
	maxConns := cfg.DBMaxConns
	if maxConns <= 0 {
		maxConns = defaultMaxConns
	}

	pc, err := pgxpool.ParseConfig(cfg.DBDSN)
	if err != nil {
		return nil, fmt.Errorf("解析 KS_DB_DSN 失败：%w", err)
	}
	pc.MaxConns = int32(maxConns)
	pc.MinConns = MinConns
	pc.MaxConnLifetime = MaxConnLifetime

	if pc.ConnConfig.RuntimeParams == nil {
		pc.ConnConfig.RuntimeParams = make(map[string]string, 4)
	}
	pc.ConnConfig.RuntimeParams["statement_timeout"] = StatementTimeout
	pc.ConnConfig.RuntimeParams["lock_timeout"] = LockTimeout
	pc.ConnConfig.RuntimeParams["idle_in_transaction_session_timeout"] = IdleInTxTimeout
	pc.ConnConfig.RuntimeParams["application_name"] = ApplicationName
	// 见 PlanCacheMode 注释：避免通用计划在检索 SQL 上退化（I-03 实测 −30%）
	pc.ConnConfig.RuntimeParams[planCacheModeParam] = PlanCacheMode
	if tracer != nil {
		pc.ConnConfig.Tracer = tracer
	}

	pool, err := pgxpool.NewWithConfig(context.Background(), pc)
	if err != nil {
		return nil, fmt.Errorf("建立连接池失败：%w", err)
	}
	return pool, nil
}

// Ping 探活（/healthz 的 db_ok、启动自检用）。连接池未初始化时也返回错误，不 panic。
func Ping(ctx context.Context, pool *pgxpool.Pool) error {
	if pool == nil {
		return errors.New("连接池未初始化")
	}
	if err := pool.Ping(ctx); err != nil {
		return fmt.Errorf("PG 不可用：%w", err)
	}
	return nil
}

// Tx 在读写事务里执行 fn：成功 COMMIT，fn 返回错误则 ROLLBACK 并把该错误原样返回。
// 默认隔离级别 Read Committed（写入纪律见 KS-SPEC.md §7）。
func Tx(ctx context.Context, pool *pgxpool.Pool, fn func(pgx.Tx) error) error {
	return txWith(ctx, pool, pgx.TxOptions{}, fn)
}

// TxReadOnly 在只读事务里执行 fn（BEGIN TRANSACTION READ ONLY）。
// 读路径用它兜底"读不写"：误写会直接报 read_only_sql_transaction，而不是悄悄写进去。
func TxReadOnly(ctx context.Context, pool *pgxpool.Pool, fn func(pgx.Tx) error) error {
	return txWith(ctx, pool, pgx.TxOptions{AccessMode: pgx.ReadOnly}, fn)
}

func txWith(ctx context.Context, pool *pgxpool.Pool, opts pgx.TxOptions, fn func(pgx.Tx) error) (err error) {
	if pool == nil {
		return errors.New("连接池未初始化")
	}

	tx, err := pool.BeginTx(ctx, opts)
	if err != nil {
		return fmt.Errorf("BEGIN 失败：%w", err)
	}

	// 无论 fn 是返回错误还是 panic，都必须把事务关掉，不能把连接还回池里挂着事务
	defer func() {
		rollbackOnErr(ctx, tx, &err, recover())
	}()

	if fnErr := fn(tx); fnErr != nil {
		err = fnErr
		return err
	}

	if commitErr := tx.Commit(ctx); commitErr != nil {
		// Commit 失败时事务已结束（pgx 会关闭它），不再 ROLLBACK
		err = fmt.Errorf("COMMIT 失败：%w", commitErr)
		return err
	}
	return nil
}

// rollbackOnErr 处理异常路径：fn 返回错误或 panic 时回滚。
// 回滚用脱离取消的 ctx：请求 ctx 已经超时/断开时，回滚也必须能执行完。
func rollbackOnErr(ctx context.Context, tx pgx.Tx, errp *error, recovered any) {
	if recovered != nil {
		rbCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		_ = tx.Rollback(rbCtx)
		panic(recovered)
	}
	if *errp == nil {
		return
	}
	rbCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if rbErr := tx.Rollback(rbCtx); rbErr != nil && !errors.Is(rbErr, pgx.ErrTxClosed) {
		*errp = errors.Join(*errp, fmt.Errorf("ROLLBACK 失败：%w", rbErr))
	}
}
