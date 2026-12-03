#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""I-03 性能冒烟：对**本地临时 KS** 灌 2,000 / 10,000 条合成教材，量四个数。

量什么（与 TASKS-KS-V1.md I-03 一一对应）：

1. `POST /v1/retrieve`（12 条 query 一批）p50 / p95 / p99；
2. claim 附加延迟：用**真实客户端** `bridge/shared_teach.fetch_remote` + 本地 merge + `report_usage`
   跑一遍"claim 会做的事"，看 ≤700 ms 的预算够不够；
3. `GET /v1/report?days=30` 耗时（人手动命令，不在热路径）；
4. 100 并发 retrieve：错误数 + p99 相对单线程是否劣化 >3×。

## 安全边界（这个脚本的第一原则）

**只碰本机临时实例，绝不碰线上库**：

- 自己 `docker run` 一个随机端口的 `postgres:16-alpine`（名字带 pid，用完 `docker rm -f`）；
- 自己 `go build` 一个 server 二进制，监听 **随机回环端口**；
- **从不读** `config.json` / `home/` 里的真实配置，**从不连** 8477 或任何外部地址；
- 启动前若发现环境里已经有 `KS_DB_DSN` / `KS_LISTEN` 就**拒绝运行**（那可能是线上/别人的实例）；
- 每个请求都带合成身份 `ou_benchopenid…` / `bench-client`，白名单文件也是临时写的。

线上库现在是"只有白名单占位/真实身份、`company_entries=0`"——这个脚本不会让它变成任何别的样子。

## 用法

    /usr/bin/python3 tools/bench_ks.py                      # 2k + 10k，全套
    /usr/bin/python3 tools/bench_ks.py --sizes 2000         # 只跑 2k（快）
    /usr/bin/python3 tools/bench_ks.py --keep               # 失败排查：保留容器/临时目录并打印路径
    /usr/bin/python3 tools/bench_ks.py --json-out /tmp/b.json

输出：终端表格 + `var/bench/ks-<n>.json`（每档一份，含原始样本）+ `var/bench/summary.json`。
`var/` 被 `.gitignore` 挡住（运行产物不进 git）；结论写给 `docs/acceptance/bench.md`。

退出码：0 全部达标；1 有指标未达标（或运行失败）；2 用法/环境问题。

依赖：docker（本机已有 `postgres:16-alpine` 镜像）、`~/.local/bin/go`、标准库。不联网。
"""

import argparse
import http.client
import json
import os
import platform
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH_DIR = REPO_ROOT / 'var' / 'bench'
PG_IMAGE = 'postgres:16-alpine'

#: 合成身份（不是任何真人的 open_id；刻意不用纯 32 位 hex，避免被脱敏门禁当成真 ID）。
OPEN_ID = 'ou_benchopenid000000000000000000001'
LABEL = 'bench-client'
OWNER_NAME = 'Bench'

#: 指标阈值（TASKS I-03 / KS-PROTOCOL §1）。
RETRIEVE_P95_MS = 50.0          # 2k 条时 retrieve 批 p95
CLAIM_BUDGET_MS = 700.0         # claim 内 KS 总预算
CONCURRENCY_P99_DEGRADE = 3.0   # 并发 p99 相对单线程的允许劣化倍数

#: 合成教材的词表（与 tests/corpus 同风格，全是通用业务词，不含真名/客户名）。
TOPICS = [
    '报价单', '价格口径', '上新流程', '交付节点', '客户确认', '库存',
    '补货', '包装尺寸', '素材', '设计出图', '运营', '复盘',
    '会议纪要', '审批', '合同', '发票', '对账', '排期',
    '需求', '验收', '灰度', '上线', '回滚', '备份',
    '恢复', '权限', '白名单', '隧道', '密钥', '环境变量',
    '日志', '监控', '告警', '工单', '值班', '周报',
    '预算', '成本', '毛利', '单价', '数量', '批次',
]
TEMPS = ['先', '再', '必须', '不要', '统一', '只在', '一律', '最多']


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


class BenchError(RuntimeError):
    """脚本自己的失败（不是被测服务的问题）。"""


def now_ms():
    return int(time.time() * 1000)


def percentile(samples, point):
    """nearest-rank 分位（与 Go bench 的常见口径一致）：sorted[ceil(p*n)-1]。"""
    if not samples:
        raise ValueError('没有样本')
    ordered = sorted(samples)
    rank = max(1, min(len(ordered), int(-(-len(ordered) * point // 100))))
    return ordered[rank - 1]


def summarize(samples):
    """把一组耗时（ms）收成 p50/p95/p99/max/mean。"""
    if not samples:
        return {'n': 0}
    return {
        'n': len(samples),
        'p50_ms': round(percentile(samples, 50), 3),
        'p95_ms': round(percentile(samples, 95), 3),
        'p99_ms': round(percentile(samples, 99), 3),
        'max_ms': round(max(samples), 3),
        'mean_ms': round(sum(samples) / len(samples), 3),
        'min_ms': round(min(samples), 3),
    }


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def run(cmd, cwd=None, env=None, check=True, timeout=600):
    result = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env,
                            capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise BenchError('命令失败（rc=%d）：%s\nstdout:\n%s\nstderr:\n%s'
                         % (result.returncode, ' '.join(map(str, cmd)),
                            result.stdout[-2000:], result.stderr[-2000:]))
    return result


def go_binary():
    for candidate in (shutil.which('go'), os.path.expanduser('~/.local/bin/go')):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    raise BenchError('找不到 go（PATH 与 ~/.local/bin 都没有）')


def docker_binary():
    binary = shutil.which('docker')
    if not binary:
        raise BenchError('找不到 docker：本地临时 PG 起不来（也可以 --pg-dsn 指向自己的测试实例）')
    return binary


def assert_local(host, port, what):
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise BenchError('%s 指向非回环地址 %r：性能冒烟只允许本地临时实例' % (what, host))
    if port == 8477:
        raise BenchError('%s 指向 8477（真实 KS 端口）：本脚本只跑临时实例' % what)


def table(rows):
    """等宽打印（中文按 2 列宽算，够用就好）。"""
    def width(text):
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(text))

    def pad(text, size):
        return str(text) + ' ' * max(0, size - width(text))

    widths = []
    for row in rows:
        for index, cell in enumerate(row):
            if index >= len(widths):
                widths.append(0)
            widths[index] = max(widths[index], width(cell))
    lines = []
    for row in rows:
        lines.append('  '.join(pad(cell, widths[index]) for index, cell in enumerate(row)).rstrip())
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# 本地临时集群：docker PG + 自建 server
# ---------------------------------------------------------------------------


class LocalCluster(object):
    """一次性的本地 KS：docker PG（随机端口）+ 自己 build 的 server（随机回环端口）。"""

    def __init__(self, workdir, keep=False, dsn=None):
        self.dir = Path(workdir)
        self.keep = keep
        self.container = 'ks-bench-%d' % os.getpid()
        self.docker = None
        self.external = bool(dsn)
        self.pg_dsn = dsn
        self.server_proc = None
        self.server_port = None
        self.server_log = self.dir / 'server.log'

    # -- PG ---------------------------------------------------------------

    def start_pg(self):
        if self.pg_dsn:
            # 允许指向"自己的"测试库；仍然强制回环，防止误连线上。
            host = self.pg_dsn.split('@')[-1].split('/')[0].split(':')[0]
            assert_local(host, 0, 'KS_DB_DSN')
            return
        self.docker = docker_binary()
        run([self.docker, 'rm', '-f', self.container], check=False)
        run([self.docker, 'run', '-d', '--name', self.container, '--rm',
             '-e', 'POSTGRES_PASSWORD=bench', '-e', 'POSTGRES_DB=ks',
             '-p', '127.0.0.1::5432', PG_IMAGE,
             # 只影响落盘耐久性，不影响查询路径；种子 1 万条快一个数量级。
             '-c', 'synchronous_commit=off', '-c', 'fsync=off'])
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            # 必须带 -d ks：只等 "accepting connections" 时，建库/建表会撞上"正在恢复"
            ready = run([self.docker, 'exec', self.container, 'pg_isready', '-U', 'postgres', '-d', 'ks'],
                        check=False)
            if ready.returncode == 0:
                break
            time.sleep(0.4)
        else:
            raise BenchError('临时 PG 60s 内没起来')
        mapping = run([self.docker, 'port', self.container, '5432']).stdout.strip()
        self.pg_port = int(mapping.rsplit(':', 1)[1])
        assert_local('127.0.0.1', self.pg_port, '临时 PG')
        self.pg_dsn = 'postgres://postgres:bench@127.0.0.1:%d/ks?sslmode=disable' % self.pg_port

    def dsn_for(self, database):
        if self.external:
            return self.pg_dsn
        return self.pg_dsn.replace('/ks?', '/%s?' % database)

    def create_database(self, name):
        if self.external:
            return
        last = None
        for _attempt in range(5):
            result = run([self.docker, 'exec', '-e', 'PGPASSWORD=bench', self.container,
                          'psql', '-U', 'postgres', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1',
                          '-c', 'CREATE DATABASE %s' % name], check=False)
            if result.returncode == 0:
                return
            last = result
            time.sleep(0.5)
        raise BenchError('建库 %s 失败：%s' % (name, (last.stderr or '').strip()[-500:]))

    def drop_database(self, name):
        if self.external:
            return
        run([self.docker, 'exec', '-e', 'PGPASSWORD=bench', self.container,
             'psql', '-U', 'postgres', '-c', 'DROP DATABASE IF EXISTS %s' % name], check=False)

    # -- server -----------------------------------------------------------

    def build_server(self):
        binary = self.dir / 'knowledge-server'
        run([go_binary(), 'build', '-o', str(binary), './cmd/knowledge-server'], cwd=REPO_ROOT / 'knowledge')
        return binary

    def start_server(self, dsn):
        binary = self.build_server()
        allowed = self.dir / 'allowed-open-ids'
        allowed.write_text('%s  %s  %s\n' % (OPEN_ID, LABEL, OWNER_NAME), encoding='utf-8')
        self.server_port = free_port()
        assert_local('127.0.0.1', self.server_port, '临时 server')
        # 显式构造环境：**不继承**外层 KS_*（那可能是线上/别人的配置）。
        env = {
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'HOME': os.environ.get('HOME', '/tmp'),
            'TMPDIR': os.environ.get('TMPDIR', '/tmp'),
            'KS_LISTEN': '127.0.0.1:%d' % self.server_port,
            'KS_DB_DSN': dsn,
            'KS_ALLOWED_OPEN_IDS_FILE': str(allowed),
            'KS_LOG_LEVEL': 'warn',
            'KS_RATE_LIMIT': '1000',      # 上限值：种子要连着写几千条
            'KS_TENANT_KEY': 'bench',
            'KS_SCOPES': 'company',
            'KS_RETRIEVE_BUDGET_MS': '320',
        }
        self.server_log.parent.mkdir(parents=True, exist_ok=True)
        log_handle = open(str(self.server_log), 'ab')
        self.server_proc = subprocess.Popen([str(binary)], env=env, stdout=log_handle, stderr=log_handle)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.server_proc.poll() is not None:
                raise BenchError('server 启动即退出（rc=%s），日志：%s\n%s'
                                 % (self.server_proc.returncode, self.server_log,
                                    self.server_log.read_text(encoding='utf-8', errors='replace')[-2000:]))
            try:
                client = HttpClient(self.server_port)
                status, raw = client.get('/healthz', anonymous=True)
                if status == 200:
                    payload = json.loads(raw)
                    if payload.get('db_ok'):
                        return payload
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        raise BenchError('server 60s 内没就绪，日志：%s' % self.server_log)

    def stop_server(self):
        if self.server_proc is None:
            return
        if self.server_proc.poll() is None:
            self.server_proc.terminate()
            try:
                self.server_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.server_proc.kill()
                self.server_proc.wait(timeout=5)
        self.server_proc = None

    def stop(self):
        self.stop_server()
        if self.docker and not self.keep:
            run([self.docker, 'rm', '-f', self.container], check=False)
        if self.keep:
            print('[keep] 临时目录：%s（容器：%s）' % (self.dir, self.container if self.docker else '(external DSN)'))


# ---------------------------------------------------------------------------
# HTTP 客户端（keep-alive；12 条 query 的批只用一条连接）
# ---------------------------------------------------------------------------


class HttpClient(object):
    def __init__(self, port, timeout=10.0):
        self.port = port
        self.timeout = timeout
        self.conn = None

    def _connection(self):
        if self.conn is None:
            self.conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=self.timeout)
        return self.conn

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None

    def send(self, method, path, payload=None, anonymous=False):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if not anonymous:
            headers['X-KS-Open-Id'] = OPEN_ID
            headers['X-KS-Label'] = LABEL
        connection = self._connection()
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, raw
        except (http.client.HTTPException, OSError):
            # 连接坏了就丢掉重建（服务端 keep-alive 到期/重启都走这条路）
            self.close()
            raise

    def get(self, path, anonymous=False):
        return self.send('GET', path, None, anonymous=anonymous)

    def post(self, path, payload):
        return self.send('POST', path, payload)

    def timed(self, method, path, payload=None):
        """发一次并返回 (status, raw, 耗时 ms)。"""
        started = time.perf_counter()
        status, raw = self.send(method, path, payload)
        return status, raw, (time.perf_counter() - started) * 1000.0


# ---------------------------------------------------------------------------
# 语料与请求体
# ---------------------------------------------------------------------------


def make_document(rng, index):
    """一条教材：3 个主题 + 一条唯一编号，长度 40~70 字（合成数据）。"""
    picks = rng.sample(TOPICS, 3)
    temp = rng.choice(TEMPS)
    text = '%s、%s、%s：%s按 %s 执行（第 %d 条）。' % (
        picks[0], picks[1], picks[2], temp, picks[0], index)
    kind = 'principle' if index % 20 == 0 else ('pointer' if index % 3 == 0 else 'fact')
    expose = 'say' if kind in ('principle', 'style') else 'know'
    name = ('%s%s' % (picks[0], picks[1]))[:16]
    return {
        'scope': 'company',
        'kind': kind,
        'expose': expose,
        'name': name,
        'text': text,
        'confidence': 1.0,
        'source': {'kind': 'feishu_doc', 'ref': 'bench-%06d' % index, 'title': '性能冒烟合成数据'},
    }


def make_queries(rng, count=12):
    queries = []
    for index in range(count):
        picks = rng.sample(TOPICS, 2)
        queries.append({'event_ref': 'evt%04d' % index,
                        'text': '关于%s和%s的约定是什么' % (picks[0], picks[1])})
    return queries


def retrieve_payload(queries, budget_ms=320):
    return {
        'hash_algo': 'nfkc-v1',
        'chat_type': 'p2p',
        'budget_ms': budget_ms,
        'note_kinds': ['fact', 'pointer', 'lesson'],
        'note_limit': 8,
        'notes_max_chars': 3400,
        'charter': {'kinds': ['principle', 'style'], 'min_confidence': 0.7,
                    'limit': 5, 'max_chars': 600},
        'local_hashes': [],
        'queries': queries,
    }


# ---------------------------------------------------------------------------
# 各段测量
# ---------------------------------------------------------------------------


def seed(client, size, rng, progress=True):
    """通过真实写端点灌数据（保证 tokens/text_hash 由服务端自己算，不靠脚本复制算法）。"""
    started = time.perf_counter()
    for index in range(size):
        payload = make_document(rng, index)
        status, raw = client.post('/v1/teachings', payload)
        if status not in (200, 201):
            raise BenchError('灌第 %d 条失败：HTTP %d %s' % (index, status, raw[:300]))
        if progress and size >= 5000 and index and index % 2000 == 0:
            elapsed = time.perf_counter() - started
            print('    已灌 %d/%d（%.1f 条/s）' % (index, size, index / elapsed))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {'count': size, 'elapsed_ms': round(elapsed_ms, 1),
            'rows_per_s': round(size / (elapsed_ms / 1000.0), 1)}


def bench_retrieve(client, queries, iterations, warmup=5):
    for _ in range(warmup):
        client.post('/v1/retrieve', retrieve_payload(queries))
    samples = []
    notes_per_batch = []
    charter_per_batch = []
    exhausted_total = 0
    statuses = {}
    for _ in range(iterations):
        status, raw, elapsed = client.timed('POST', '/v1/retrieve', retrieve_payload(queries))
        statuses[status] = statuses.get(status, 0) + 1
        samples.append(elapsed)
        payload = json.loads(raw)
        notes = charter = 0
        for block in (payload.get('results') or {}).values():
            notes += len(block.get('notes') or [])
            charter += len(block.get('charter') or [])
        notes_per_batch.append(notes)
        charter_per_batch.append(charter)
        exhausted_total += len(payload.get('budget_exhausted') or [])
    summary = summarize(samples)
    summary.update({
        'iterations': iterations,
        'statuses': statuses,
        'queries_per_batch': len(queries),
        'notes_per_batch_avg': round(sum(notes_per_batch) / len(notes_per_batch), 2),
        'charter_per_batch_avg': round(sum(charter_per_batch) / len(charter_per_batch), 2),
        'budget_exhausted_total': exhausted_total,
    })
    return summary


def bench_retrieve_single(client, queries, iterations, warmup=5):
    """单条 query 的 retrieve（与 SEARCH-ENGINE-EVAL.md 的 p50/p95 口径一致）。

    为什么单独量：`SEARCH-ENGINE-EVAL.md` 的 2k/10k 数字是"一条查询一次"，
    I-03 的"2k p95 ≤50ms"只有按同一口径才可比较；12 条一批是 claim 的真实用法，
    两者都记（批的那份还要对 budget_ms）。
    """
    query = queries[0]
    for _ in range(warmup):
        client.post('/v1/retrieve', retrieve_payload([query]))
    samples = []
    notes = []
    for _ in range(iterations):
        status, raw, elapsed = client.timed('POST', '/v1/retrieve', retrieve_payload([query]))
        if status != 200:
            raise BenchError('单条 retrieve 返回 HTTP %d：%s' % (status, raw[:200]))
        samples.append(elapsed)
        data = json.loads(raw)
        block = (data.get('results') or {}).get(query['event_ref']) or {}
        notes.append(len(block.get('notes') or []) + len(block.get('charter') or []))
    summary = summarize(samples)
    summary.update({'iterations': iterations, 'query': query['text'],
                    'notes_avg': round(sum(notes) / len(notes), 2)})
    return summary


def bench_claim(client, queries, home, iterations, events_per_batch=12):
    """claim 附加延迟：真实客户端 fetch_remote + 本地 merge + report_usage。"""
    sys.path.insert(0, str(REPO_ROOT))
    import bridge.shared_teach as shared_teach  # noqa: E402  (需要仓库根在 sys.path)

    items = [{'event_ref': query['event_ref'], 'text': query['text']} for query in queries[:events_per_batch]]
    totals = []
    fetches = []
    usages = []
    states = {}
    for _ in range(iterations):
        started = time.perf_counter()
        result = shared_teach.fetch_remote(home, items)
        fetch_ms = (time.perf_counter() - started) * 1000.0
        states[result.get('state')] = states.get(result.get('state'), 0) + 1
        # 本地 merge：按 text_hash/id 去重（claim 里这段是纯 CPU，一起计进附加延迟）
        # usage 的语义是"每个 event_ref 一份被注入的 id 列表"（KS-SPEC §5.3），所以按 ref 收。
        per_ref = {}
        for ref, block in (result.get('results') or {}).items():
            ids = []
            seen = set()
            for item in (block.get('notes') or []) + (block.get('charter') or []):
                key = item.get('id')
                if key and key not in seen:
                    seen.add(key)
                    ids.append(key)
            if ids:
                per_ref[ref] = ids
        events = [{'event_ref': ref, 'teaching_ids': ids}
                  for ref, ids in sorted(per_ref.items())]
        usage_ms = 0.0
        if events:
            usage_started = time.perf_counter()
            shared_teach.report_usage(home, events)
            usage_ms = (time.perf_counter() - usage_started) * 1000.0
        total_ms = (time.perf_counter() - started) * 1000.0
        totals.append(total_ms)
        fetches.append(fetch_ms)
        usages.append(usage_ms)
    summary = summarize(totals)
    summary.update({
        'iterations': iterations,
        'states': states,
        'fetch': summarize(fetches),
        'usage': summarize([value for value in usages if value > 0]) if any(usages) else {'n': 0},
        'budget_ms': CLAIM_BUDGET_MS,
        'within_budget': (summary.get('p95_ms', 0) <= CLAIM_BUDGET_MS),
    })
    return summary


def bench_report(client, iterations):
    for _ in range(2):
        client.get('/v1/report?days=30')
    samples = []
    statuses = {}
    for _ in range(iterations):
        status, raw, elapsed = client.timed('GET', '/v1/report?days=30')
        statuses[status] = statuses.get(status, 0) + 1
        samples.append(elapsed)
    summary = summarize(samples)
    summary.update({'iterations': iterations, 'statuses': statuses})
    return summary


def bench_concurrency(port, queries, concurrency):
    """100 个并发 retrieve（各用一条连接，barrier 同时发车）。"""
    barrier = threading.Barrier(concurrency)
    latencies = [0.0] * concurrency
    statuses = [0] * concurrency
    errors = []

    def worker(slot):
        client = None
        try:
            client = HttpClient(port, timeout=30.0)
            barrier.wait(timeout=60)
            status, raw, elapsed = client.timed('POST', '/v1/retrieve', retrieve_payload(queries))
            latencies[slot] = elapsed
            statuses[slot] = status
        except Exception as error:  # noqa: BLE001 - 并发段只关心"有没有错"
            errors.append('%s: %s' % (type(error).__name__, error))
        finally:
            if client is not None:
                client.close()

    threads = [threading.Thread(target=worker, args=(slot,), name='bench-conc-%d' % slot)
               for slot in range(concurrency)]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    wall_ms = (time.perf_counter() - started) * 1000.0
    ok = [value for value, status in zip(latencies, statuses) if status == 200]
    summary = summarize(ok) if ok else {'n': 0}
    summary.update({
        'concurrency': concurrency,
        'errors': len(errors) + sum(1 for status in statuses if status not in (0, 200)),
        'error_samples': errors[:5],
        'statuses': {str(status): statuses.count(status) for status in sorted(set(statuses))},
        'wall_ms': round(wall_ms, 1),
    })
    return summary


# ---------------------------------------------------------------------------
# 一档规模：起库 → 起服务 → 灌 → 测 → 收
# ---------------------------------------------------------------------------


def bench_size(cluster, size, args):
    print('\n=== %d 条 ===' % size)
    database = 'ksbench_%d' % size
    cluster.create_database(database)
    dsn = cluster.dsn_for(database)
    try:
        healthz = cluster.start_server(dsn)
        client = HttpClient(cluster.server_port)
        rng = random.Random(20261127 + size)
        queries = make_queries(rng)

        print('  灌数据（走真实写端点，tokens/text_hash 由服务端算）…')
        seed_info = seed(client, size, random.Random(20261127 + size))
        print('  灌完：%d 条，%.1f s（%.0f 条/s）'
              % (size, seed_info['elapsed_ms'] / 1000.0, seed_info['rows_per_s']))

        status, raw = client.get('/healthz', anonymous=True)
        entries = json.loads(raw).get('company_entries')
        if entries != size:
            raise BenchError('healthz.company_entries=%r，期望 %d（灌数据不完整）' % (entries, size))

        answer = {'size': size, 'seed': seed_info, 'healthz': healthz}

        print('  retrieve（单条 query，与 SEARCH-ENGINE-EVAL 同口径）…')
        retrieve_single = bench_retrieve_single(client, queries, args.iterations)
        answer['retrieve_single'] = retrieve_single
        print('    p50=%.2fms p95=%.2fms p99=%.2fms（命中 %.1f 条/次）'
              % (retrieve_single['p50_ms'], retrieve_single['p95_ms'], retrieve_single['p99_ms'],
                 retrieve_single['notes_avg']))

        print('  retrieve（12 queries 一批，claim 的真实用法）…')
        retrieve = bench_retrieve(client, queries, args.iterations)
        answer['retrieve'] = retrieve
        print('    p50=%.2fms p95=%.2fms p99=%.2fms（每批 notes≈%.1f）'
              % (retrieve['p50_ms'], _value(retrieve), retrieve['p99_ms'],
                 _value(retrieve, 'notes_per_batch_avg')))

        print('  claim 附加延迟（真实客户端 fetch+merge+usage）…')
        home = writer_client_home(cluster.dir, cluster.server_port)
        claim = bench_claim(client, queries, home, args.claim_iterations)
        answer['claim'] = claim
        print('    p50=%.2fms p95=%.2fms max=%.2fms（states=%s，≤%.0fms 预算：%s）'
              % (claim['p50_ms'], claim['p95_ms'], claim['max_ms'], claim['states'],
                 CLAIM_BUDGET_MS, 'OK' if claim['within_budget'] else '超了'))

        print('  report（/v1/report?days=30）…')
        report = bench_report(client, args.report_iterations)
        answer['report'] = report
        print('    p50=%.2fms p95=%.2fms' % (report['p50_ms'], report['p95_ms']))

        print('  并发 retrieve（%d 并发）…' % args.concurrency)
        concurrency = bench_concurrency(cluster.server_port, queries, args.concurrency)
        answer['concurrency'] = concurrency
        print('    p99=%.2fms errors=%d（单线程 p99=%.2fms，劣化 %.2f×）'
              % (concurrency.get('p99_ms', 0), concurrency['errors'], retrieve['p99_ms'],
                 concurrency.get('p99_ms', 0) / max(retrieve['p99_ms'], 0.001)))

        answer['verdict'] = judge(size, retrieve_single, retrieve, claim, concurrency)
        client.close()
        return answer
    finally:
        cluster.stop_server()
        cluster.drop_database(database)


def _value(summary, key='p95_ms'):
    """小工具：取字段但允许缺失（打印用）。"""
    return summary.get(key, 0.0)


def writer_client_home(directory, port):
    """给真实客户端准备一个假 home（只有 config.json；不读真实配置）。"""
    home = Path(directory) / 'client-home'
    home.mkdir(parents=True, exist_ok=True)
    (home / 'config.json').write_text(json.dumps({
        'target_open_id': OPEN_ID,
        'knowledge': {'enabled': True, 'host': '127.0.0.1', 'port': port,
                      'scopes': ['company'], 'send_query_text': True, 'label': LABEL},
    }, ensure_ascii=False), encoding='utf-8')
    return home


def judge(size, retrieve_single, retrieve, claim, concurrency):
    checks = []
    if size <= 2000:
        checks.append(('单条 retrieve p95 ≤ %.0f ms' % RETRIEVE_P95_MS,
                       retrieve_single['p95_ms'] <= RETRIEVE_P95_MS, retrieve_single['p95_ms']))
    # 12 条一批是 claim 的真实用法：看它有没有撞 budget_ms 的保险丝（撞了说明预算不够）
    exhausted = retrieve.get('budget_exhausted_total', 0)
    checks.append(('12 条批无 budget_exhausted（budget_ms=320）', exhausted == 0, exhausted))
    checks.append(('12 条批 p95 ≤ budget_ms 320', retrieve['p95_ms'] <= 320.0, retrieve['p95_ms']))
    checks.append(('claim 附加延迟 p95 ≤ %.0f ms' % CLAIM_BUDGET_MS,
                   claim['p95_ms'] <= CLAIM_BUDGET_MS, claim['p95_ms']))
    sequential_p99 = max(retrieve['p99_ms'], 0.001)
    checks.append(('并发 p99 ≤ %.0f× 单线程 p99' % CONCURRENCY_P99_DEGRADE,
                   concurrency.get('p99_ms', 0) <= CONCURRENCY_P99_DEGRADE * sequential_p99,
                   round(concurrency.get('p99_ms', 0) / sequential_p99, 2)))
    checks.append(('并发无错误', concurrency['errors'] == 0, concurrency['errors']))
    return {
        'checks': [{'name': name, 'ok': bool(ok), 'value': value} for name, ok, value in checks],
        'ok': all(ok for _name, ok, _value in checks),
    }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def machine_info():
    commit = run(['git', 'rev-parse', '--short', 'HEAD'], cwd=REPO_ROOT, check=False).stdout.strip()
    go = run([go_binary(), 'version'], check=False).stdout.strip()
    try:
        docker = run([docker_binary(), 'version', '--format', '{{.Server.Version}}'], check=False).stdout.strip()
    except BenchError:
        docker = ''
    return {
        'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'date': time.strftime('%Y-%m-%d'),
        'commit': commit or '(no-git)',
        'os': platform.platform(),
        'machine': platform.machine(),
        'python': sys.version.split()[0],
        'cpu': os.cpu_count(),
        'go': go,
        'docker': docker,
        'note': '本地 docker + 临时回环实例；PG 容器开了 synchronous_commit=off/fsync=off（只影响写入耐久性）',
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='I-03 性能冒烟：本地临时 KS 灌 2k/10k 条')
    parser.add_argument('--sizes', default='2000,10000', help='逗号分隔的规模，默认 2000,10000')
    parser.add_argument('--iterations', type=int, default=60, help='retrieve 采样次数（默认 60）')
    parser.add_argument('--claim-iterations', type=int, default=20, help='claim 附加延迟采样次数（默认 20）')
    parser.add_argument('--report-iterations', type=int, default=20, help='report 采样次数（默认 20）')
    parser.add_argument('--concurrency', type=int, default=100, help='并发 retrieve 数（默认 100）')
    parser.add_argument('--json-out', default='', help='额外写一份完整结果 JSON')
    parser.add_argument('--keep', action='store_true', help='保留容器/临时目录（排查用）')
    parser.add_argument('--pg-dsn', default='', help='用已有的**本地**测试实例（不建库、只跑一档）')
    args = parser.parse_args(argv)

    if os.environ.get('KS_DB_DSN') or os.environ.get('KS_LISTEN'):
        print('拒绝运行：环境里已有 KS_DB_DSN / KS_LISTEN（可能是线上或别人的实例）。'
              '本脚本只跑自己起的临时实例。', file=sys.stderr)
        return 2
    try:
        sizes = [int(part) for part in args.sizes.split(',') if part.strip()]
    except ValueError:
        print('--sizes 要的是逗号分隔的整数', file=sys.stderr)
        return 2
    if not sizes or any(size < 100 for size in sizes):
        print('--sizes 每档至少 100 条', file=sys.stderr)
        return 2
    if args.pg_dsn and len(sizes) > 1:
        print('--pg-dsn 模式下只允许一档（同一个库会被灌混）', file=sys.stderr)
        return 2

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix='ks-bench-'))
    cluster = LocalCluster(workdir, keep=args.keep, dsn=args.pg_dsn or None)
    info = machine_info()
    print('本地性能冒烟（I-03）——只碰本机临时实例')
    print('  机器 : %s / %d cores' % (info['os'], info['cpu'] or 0))
    print('  commit: %s   python %s   %s' % (info['commit'], info['python'], info['go']))
    print('  临时目录: %s' % workdir)
    answers = []
    exit_code = 0
    try:
        cluster.start_pg()
        print('  临时 PG: %s:%s' % ('127.0.0.1', getattr(cluster, 'pg_port', '?')))
        for index, size in enumerate(sizes):
            answer = bench_size(cluster, size, args)
            answer['env'] = info
            answers.append(answer)
            (BENCH_DIR / ('ks-%d.json' % size)).write_text(
                json.dumps(answer, ensure_ascii=False, indent=2), encoding='utf-8')
            if not answer['verdict']['ok']:
                exit_code = 1
        summary = {'env': info, 'results': answers}
        (BENCH_DIR / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                                encoding='utf-8')
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                           encoding='utf-8')
    except BenchError as error:
        print('\n[失败] %s' % error, file=sys.stderr)
        exit_code = 1
    except Exception:  # noqa: BLE001 - 冒烟脚本也要把栈打出来
        print('\n[失败] 未预期异常：', file=sys.stderr)
        traceback.print_exc()
        exit_code = 1
    finally:
        cluster.stop()
        if args.keep:
            print('[keep] 结果 JSON: %s' % BENCH_DIR)
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    if answers:
        print('\n=========================== 结果 ===========================')
        rows = [['规模', '单条 p50', '单条 p95', '12批 p50', '12批 p95', 'claim p95', 'report p50', '并发 p99', 'errors', '结论']]
        for answer in answers:
            retrieve = answer['retrieve']
            single = answer['retrieve_single']
            rows.append([
                '%d' % answer['size'],
                '%.2fms' % single['p50_ms'],
                '%.2fms' % single['p95_ms'],
                '%.2fms' % retrieve['p50_ms'],
                '%.2fms' % retrieve['p95_ms'],
                '%.2fms' % answer['claim']['p95_ms'],
                '%.2fms' % answer['report']['p50_ms'],
                '%.2fms' % answer['concurrency'].get('p99_ms', 0),
                '%d' % answer['concurrency']['errors'],
                'PASS' if answer['verdict']['ok'] else 'FAIL',
            ])
        print(table(rows))
        for answer in answers:
            for check in answer['verdict']['checks']:
                if not check['ok']:
                    print('  [未达标] %d 条：%s = %s' % (answer['size'], check['name'], check['value']))
        print('\n结果 JSON：%s' % BENCH_DIR)
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
