package httpapi

import "errors"

// errDays 是 days 查询参数非法（字段级 → 400 invalid_field）。
var errDays = errors.New("days 必须是正整数（默认 30，上限 365）")
