package httpapi

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"

	"feishu.local/knowledge/internal/auth"
)

// decodeBody 是所有 JSON handler 的统一入口：
//   - 请求体 > 64 KiB → 413 too_large
//   - 坏 JSON / 空 body → 400 bad_request
//   - body 里出现身份字段 → 400 identity_in_body（身份只认请求头）
//   - body 里出现 owner_name → WARN 后忽略（展示字段，不报 400，避免版本锁死）
//
// 未知字段一律忽略（KS-SPEC.md §5.2"未知字段忽略"，也是 §11 的兼容纪律）。
func (h *Handler) decodeBody(r *http.Request, dst any) error {
	raw, err := io.ReadAll(r.Body)
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			return ErrTooLarge
		}
		return fmt.Errorf("%w：读请求体失败", ErrBadRequest)
	}
	if len(raw) == 0 {
		return fmt.Errorf("%w：请求体为空", ErrBadRequest)
	}

	body, err := auth.DecodeObject(raw)
	if err != nil {
		return fmt.Errorf("%w：%v", ErrBadRequest, err)
	}
	if err := auth.CheckIdentityInBody(body); err != nil {
		return err
	}
	if auth.HasOwnerNameInBody(body) {
		h.log.Warn("请求体带 owner_name：忽略（owner_name 取自白名单该行）", "req_id", ReqID(r.Context()))
	}

	if err := json.Unmarshal(raw, dst); err != nil {
		return fmt.Errorf("%w：%v", ErrBadRequest, err)
	}
	return nil
}
