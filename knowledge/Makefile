# KS（Knowledge Service）构建链 —— 对应 KS-IMPLEMENTATION.md §10。
# 目标主机是 Linux x86_64；本机 macOS 也能跑（sha256 命令自动选择）。
# CGO_ENABLED=0：出静态二进制，目标主机不需要 glibc 之外的东西，也不需要 cgo。

GO      ?= go
PYTHON  ?= python3
VERSION ?= 1.0.0
BIN_DIR := bin
LD_SERVER := -s -w -X main.version=$(VERSION)
LD_ADMIN  := -s -w -X main.version=$(VERSION)

# Linux 上是 sha256sum，macOS 上是 shasum -a 256
SHA256 := $(shell command -v sha256sum >/dev/null 2>&1 && echo sha256sum || echo 'shasum -a 256')

.PHONY: all build server admin vet test tidy corpus-check corpus build-id clean

all: build

build: server admin

server:
	CGO_ENABLED=0 $(GO) build -trimpath -ldflags="$(LD_SERVER)" -o $(BIN_DIR)/knowledge-server ./cmd/knowledge-server

admin:
	CGO_ENABLED=0 $(GO) build -trimpath -ldflags="$(LD_ADMIN)" -o $(BIN_DIR)/knowledge-admin ./cmd/knowledge-admin

vet:
	$(GO) vet ./...

test:
	$(GO) vet ./... && CGO_ENABLED=0 $(GO) test ./... -count=1

tidy:
	$(GO) mod tidy

# 一致性语料是 Q-01 的产物（仓库根 tools/gen_token_corpus.py + tests/corpus/）。
# `make corpus` 只拷不改：把语料与基线哈希复制进包内供 go:embed；校验用 corpus-check。
CORPUS_SRC    := ../tests/corpus/token_conformance.jsonl
CORPUS_HASH_SRC := ../tests/corpus/norm_impl_hash.txt
CORPUS_DST    := internal/textnorm/corpus.jsonl
CORPUS_HASH_DST := internal/textnorm/corpus_impl_hash.txt

corpus:
	@test -f ../tools/gen_token_corpus.py || { echo "缺少 ../tools/gen_token_corpus.py（Q-01 产出）" >&2; exit 2; }
	$(PYTHON) ../tools/gen_token_corpus.py --check
	cp $(CORPUS_SRC) $(CORPUS_DST)
	cp $(CORPUS_HASH_SRC) $(CORPUS_HASH_DST)

corpus-check:
	@test -f ../tools/gen_token_corpus.py || { echo "缺少 ../tools/gen_token_corpus.py（Q-01 产出）" >&2; exit 2; }
	$(PYTHON) ../tools/gen_token_corpus.py --check
	@cmp -s $(CORPUS_SRC) $(CORPUS_DST) || { echo "$(CORPUS_DST) 与仓库语料不一致（make corpus 只拷不改）" >&2; exit 1; }
	@cmp -s $(CORPUS_HASH_SRC) $(CORPUS_HASH_DST) || { echo "$(CORPUS_HASH_DST) 与仓库基线不一致（make corpus）" >&2; exit 1; }

# build_id = git 短哈希 + 二进制 sha256 前 8 位（KS-RUNBOOK §6.1）
build-id: server
	@printf '%s-%s\n' "$$(git rev-parse --short HEAD)" "$$($(SHA256) $(BIN_DIR)/knowledge-server | cut -c1-8)"

clean:
	rm -rf $(BIN_DIR)
