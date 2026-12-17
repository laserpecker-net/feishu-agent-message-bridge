package schema

import "time"

// nowMS 与库里所有 *_ms 字段同一口径（Unix 毫秒）。
func nowMS() int64 { return time.Now().UnixMilli() }
