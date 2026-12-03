package httpapi

import (
	"sync"
	"time"
)

// rateLimiter 是"每个 open_id 一个令牌桶"（KS-SPEC.md §5.0/§8）。
//
// 为什么不是全局桶：限流要按人算，不能一个人刷满把所有人挡住。
// 为什么放进程内：v1 单实例；多实例要换成集中式（v2 的事，别提前做）。
type rateLimiter struct {
	mu      sync.Mutex
	buckets map[string]*bucket
	rate    float64 // 每秒补充的令牌数
	burst   float64 // 桶容量
	now     func() time.Time

	// 桶太多时做一次惰性清理，防止"每次换 open_id"把内存撑大
	pruneAt   int
	idleLimit time.Duration
}

type bucket struct {
	tokens float64
	last   time.Time
}

func newRateLimiter(rate, burst float64, now func() time.Time) *rateLimiter {
	if rate <= 0 {
		rate = 20
	}
	if burst <= 0 {
		burst = 2 * rate
	}
	if now == nil {
		now = time.Now
	}
	return &rateLimiter{
		buckets:   make(map[string]*bucket),
		rate:      rate,
		burst:     burst,
		now:       now,
		pruneAt:   4096,
		idleLimit: 10 * time.Minute,
	}
}

// allow 判断这次请求能不能放行（等价于"取走一个令牌"）。
func (l *rateLimiter) allow(key string) bool {
	if key == "" {
		return true
	}

	l.mu.Lock()
	defer l.mu.Unlock()

	now := l.now()
	b, ok := l.buckets[key]
	if !ok {
		b = &bucket{tokens: l.burst, last: now}
		l.buckets[key] = b
		if len(l.buckets) >= l.pruneAt {
			l.pruneLocked(now)
		}
	} else if elapsed := now.Sub(b.last).Seconds(); elapsed > 0 {
		b.tokens = min(l.burst, b.tokens+elapsed*l.rate)
		b.last = now
	}

	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// pruneLocked 丢掉长时间没动的桶（调用方已持锁）。
func (l *rateLimiter) pruneLocked(now time.Time) {
	for key, b := range l.buckets {
		if now.Sub(b.last) > l.idleLimit {
			delete(l.buckets, key)
		}
	}
}
