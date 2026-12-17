package httpapi

import (
	"crypto/sha256"
	"encoding/hex"
)

// sha256Sum 与 auth.hashID 同一算法，测试断言用。
func sha256Sum(value string) string {
	sum := sha256.Sum256([]byte(value))
	return hex.EncodeToString(sum[:])
}
