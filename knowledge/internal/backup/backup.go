// Package backup 用 `pg_dump -Fc` 生成一致性快照（KS-SPEC.md §8：逻辑备份，不阻塞读写）。
//
// 单一来源：迁移前备份（internal/schema）与 `knowledge-admin backup` 都调这里，
// 不各自拼一遍命令行参数——那种重复最后一定会出现"两处参数不一致"。
package backup

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// EnvBinary 可覆盖 pg_dump 可执行文件（测试用假脚本 / 运维换版本时用）。
const EnvBinary = "KS_PG_DUMP"

// DumpFileMode 是 dump 文件的权限：0600（含共享教材正文与 owner_open_id，不能 group/other 可读）。
const DumpFileMode os.FileMode = 0o600

// Options 控制备份行为。
type Options struct {
	// Dir 是输出目录（KS_BACKUP_DIR）；会按 0700 创建。
	Dir string
	// Binary 覆盖 pg_dump 路径；空表示 $KS_PG_DUMP 或 "pg_dump"。
	Binary string
	// Prefix 是文件名前缀（默认 "ks"；迁移前备份用 "ks-migrate"）。
	Prefix string
	// Now 注入时钟（文件名可预测，测试友好）。
	Now func() time.Time
}

// Dump 生成 `pg_dump -Fc` 文件，返回绝对路径。
//
// 连接参数从 pgxpool 的配置里取（unix socket / TCP 都支持），不读环境变量——
// 免得"备份连的是另一个库"。
func Dump(ctx context.Context, pool *pgxpool.Pool, opts Options) (string, error) {
	if pool == nil {
		return "", errors.New("连接池未初始化：无法确定要备份哪个库")
	}
	if strings.TrimSpace(opts.Dir) == "" {
		return "", errors.New("备份目录为空（KS_BACKUP_DIR 必须配置）")
	}
	if err := os.MkdirAll(opts.Dir, 0o700); err != nil {
		return "", fmt.Errorf("建备份目录 %s 失败：%w", opts.Dir, err)
	}

	now := opts.Now
	if now == nil {
		now = time.Now
	}
	prefix := opts.Prefix
	if prefix == "" {
		prefix = "ks"
	}
	out := filepath.Join(opts.Dir, prefix+"-"+now().UTC().Format("20060102T150405Z")+".dump")

	binary := opts.Binary
	if binary == "" {
		binary = os.Getenv(EnvBinary)
	}
	if binary == "" {
		binary = "pg_dump"
	}

	cc := pool.Config().ConnConfig
	args := []string{"-Fc", "-f", out}
	if cc.Host != "" {
		args = append(args, "-h", cc.Host)
	}
	if cc.Port != 0 {
		args = append(args, "-p", strconv.Itoa(int(cc.Port)))
	}
	if cc.User != "" {
		args = append(args, "-U", cc.User)
	}
	if cc.Database != "" {
		args = append(args, "-d", cc.Database)
	}

	cmd := exec.CommandContext(ctx, binary, args...)
	if cc.Password != "" {
		cmd.Env = append(os.Environ(), "PGPASSWORD="+cc.Password)
	}
	combined, err := cmd.CombinedOutput()
	if err != nil {
		_ = os.Remove(out) // 半份 dump 比没有 dump 更危险：删掉
		return "", fmt.Errorf("%s 失败：%w：%s", binary, err, strings.TrimSpace(string(combined)))
	}

	// dump 是**全库快照**（含共享教材正文与 owner_open_id），必须是 0600（RUNBOOK §1.1）。
	// pg_dump 自己按 umask 建文件（真机实测 0664），而且这条路有三个调用点
	//（手动 backup / 迁移前 ks-migrate-* / 将来的定时备份），只能在这里收口。
	if err := os.Chmod(out, DumpFileMode); err != nil {
		_ = os.Remove(out) // 权限没设上就别留：宁可没有备份，也不要一份人人可读的备份
		return "", fmt.Errorf("备份文件权限收紧到 %#o 失败：%w", DumpFileMode, err)
	}
	return out, nil
}
