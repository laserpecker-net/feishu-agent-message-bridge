package httpapi

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"feishu.local/knowledge/internal/auth"
	"feishu.local/knowledge/internal/buildinfo"
	"feishu.local/knowledge/internal/policy"
	"feishu.local/knowledge/internal/search"
)

// 请求体上限（KS-SPEC.md §5.2）。
const (
	MaxRetrieveQueries     = search.MaxQueries
	MaxLocalHashes         = 500
	MaxRequestBudgetMs     = 400 // 服务端接受上限；客户端协议要求 ≤320（留 80ms 余量）
	defaultRequestBudgetMs = 300
)

type retrieveCharterRequest struct {
	Kinds         []string `json:"kinds"`
	MinConfidence float64  `json:"min_confidence"`
	Limit         int      `json:"limit"`
	MaxChars      int      `json:"max_chars"`
}

type retrieveQueryRequest struct {
	EventRef string `json:"event_ref"`
	Text     string `json:"text"`
}

type retrieveRequest struct {
	HashAlgo      string                 `json:"hash_algo"`
	ChatType      string                 `json:"chat_type"`
	BudgetMs      int                    `json:"budget_ms"`
	NoteKinds     []string               `json:"note_kinds"`
	NoteLimit     int                    `json:"note_limit"`
	NotesMaxChars int                    `json:"notes_max_chars"`
	Charter       retrieveCharterRequest `json:"charter"`
	LocalHashes   []string               `json:"local_hashes"`
	Queries       []retrieveQueryRequest `json:"queries"`
}

type retrieveResponse struct {
	OK              bool                     `json:"ok"`
	API             string                   `json:"api"`
	Rev             int64                    `json:"rev"`
	HashAlgo        string                   `json:"hash_algo"`
	NormImplHash    string                   `json:"norm_impl_hash"`
	Results         map[string]search.Result `json:"results"`
	BudgetExhausted []string                 `json:"budget_exhausted"`
}

// retrieve 是 claim 主路径（KS-SPEC.md §5.2）：≤12 条 query，按请求顺序在预算内处理。
func (h *Handler) retrieve(w http.ResponseWriter, r *http.Request, actor auth.Actor) {
	if h.deps.Searcher == nil {
		writeError(w, r, h.log, ErrUnavailable)
		return
	}
	if !policy.Visible(actor, policy.Subject{}) { // v1 恒真；读判定只走 policy
		writeError(w, r, h.log, ErrNotAllowedForbidden)
		return
	}

	var req retrieveRequest
	if err := h.decodeBody(r, &req); err != nil {
		writeError(w, r, h.log, err)
		return
	}
	if err := h.validateRetrieve(req); err != nil {
		writeError(w, r, h.log, err)
		return
	}

	budgetMs := req.BudgetMs
	if budgetMs <= 0 {
		budgetMs = defaultRequestBudgetMs
	}

	batch := search.BatchRequest{
		Budget:      time.Duration(budgetMs) * time.Millisecond,
		LocalHashes: req.LocalHashes,
		// 可见性判定走 policy（v1 恒真；v2 只改 policy，不改 handler）
		Visible: func(sub search.Subject) bool {
			return policy.Visible(actor, policy.Subject{Owner: sub.OwnerOpenID, Scope: sub.Scope, Status: "active"})
		},
	}
	for _, q := range req.Queries {
		batch.Queries = append(batch.Queries, search.Query{
			EventRef:      q.EventRef,
			Text:          q.Text,
			ChatType:      req.ChatType,
			NoteKinds:     req.NoteKinds,
			NoteLimit:     req.NoteLimit,
			NotesMaxChars: req.NotesMaxChars,
			Charter: search.CharterSpec{
				Kinds:         req.Charter.Kinds,
				MinConfidence: req.Charter.MinConfidence,
				Limit:         req.Charter.Limit,
				MaxChars:      req.Charter.MaxChars,
			},
		})
	}

	res, err := h.deps.Searcher.RetrieveBatch(r.Context(), batch)
	if err != nil {
		writeError(w, r, h.log, err)
		return
	}

	rev := int64(0)
	if h.deps.DB != nil {
		if v, err := readMetaInt(r.Context(), h.deps.DB, "rev"); err == nil {
			rev = v
		}
	}

	writeJSON(w, http.StatusOK, retrieveResponse{
		OK:              true,
		API:             buildinfo.APIVersion,
		Rev:             rev,
		HashAlgo:        h.deps.HashAlgo,
		NormImplHash:    h.deps.NormImplHash,
		Results:         res.Results,
		BudgetExhausted: res.BudgetExhausted,
	})
}

// validateRetrieve 校验请求字段（KS-SPEC.md §5.2/§5.0）。
func (h *Handler) validateRetrieve(req retrieveRequest) error {
	if req.HashAlgo != "" && req.HashAlgo != h.deps.HashAlgo {
		return &APIError{Status: http.StatusBadRequest, Code: "hash_algo_mismatch",
			Message: "hash_algo 与 KS 不一致（客户端应停报 usage 并提示升级）"}
	}
	if n := len(req.Queries); n < 1 || n > MaxRetrieveQueries {
		return InvalidField(errQueries)
	}
	if n := len(req.LocalHashes); n > MaxLocalHashes {
		return InvalidField(errLocalHashes)
	}
	if req.BudgetMs < 0 || req.BudgetMs > MaxRequestBudgetMs {
		return InvalidField(errBudget)
	}
	for i, q := range req.Queries {
		if q.EventRef == "" || len(q.EventRef) > 64 {
			return InvalidField(fmt.Errorf("queries[%d].event_ref 长度必须是 1..64", i))
		}
	}
	return nil
}

// readMetaInt 只读工具：读 ks_meta 的整数键（/healthz 与 /v1/retrieve 都用）。
func readMetaInt(ctx context.Context, pool *pgxpool.Pool, key string) (int64, error) {
	var raw string
	if err := pool.QueryRow(ctx, `SELECT value FROM ks_meta WHERE key = $1`, key).Scan(&raw); err != nil {
		return 0, err
	}
	return parseMetaInt(raw), nil
}

var (
	errQueries     = errors.New("queries 必须是 1..12 条（KS-SPEC.md §5.2）")
	errLocalHashes = errors.New("local_hashes 不能超过 500 条（32 hex/条 ≈ 16 KB 预算）")
	errBudget      = errors.New("budget_ms 必须在 1..400 之间（客户端协议要求 ≤320）")
)
