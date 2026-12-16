package llm

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

const okBody = `{"candidates":[{"content":{"parts":[{"text":"{\"findings\": [], \"summary\": \"ok\"}"}]},"finishReason":"STOP"}],` +
	`"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"thoughtsTokenCount":7}}`

const blockedBody = `{"promptFeedback":{"blockReason":"OTHER"},"usageMetadata":{"promptTokenCount":83297}}`

const quotaBody = `{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [{"retryDelay": "22s"}]}}`

// reply is one scripted HTTP answer.
type reply struct {
	status int
	body   string
	header map[string]string
}

// fakeGemini serves scripted replies and records each request's body.
type fakeGemini struct {
	mu          sync.Mutex
	replies     []reply
	requests    []geminiRequest
	rawRequests []string
	keys        []string
}

func (f *fakeGemini) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	b, _ := io.ReadAll(r.Body)
	var req geminiRequest
	_ = json.Unmarshal(b, &req)
	f.mu.Lock()
	f.requests = append(f.requests, req)
	f.rawRequests = append(f.rawRequests, string(b))
	f.keys = append(f.keys, r.Header.Get("x-goog-api-key"))
	rep := reply{status: 200, body: okBody}
	if len(f.replies) > 0 {
		rep = f.replies[0]
		if len(f.replies) > 1 {
			f.replies = f.replies[1:]
		}
	}
	f.mu.Unlock()
	for k, v := range rep.header {
		w.Header().Set(k, v)
	}
	w.WriteHeader(rep.status)
	io.WriteString(w, rep.body)
}

func newTestGemini(t *testing.T, f *fakeGemini, opts ...GeminiOption) (*Gemini, *[]time.Duration) {
	t.Helper()
	srv := httptest.NewServer(f)
	t.Cleanup(srv.Close)
	var sleeps []time.Duration
	opts = append([]GeminiOption{
		WithGeminiBaseURL(srv.URL),
		WithGeminiModel("flash"),
		WithGeminiSleep(func(_ context.Context, d time.Duration) error { sleeps = append(sleeps, d); return nil }),
	}, opts...)
	return NewGemini("test-key", opts...), &sleeps
}

func TestGeminiRequestAndUsage(t *testing.T) {
	f := &fakeGemini{}
	g, _ := newTestGemini(t, f, WithGeminiTemperature(0.2))
	resp, err := g.Complete(context.Background(), Request{System: "sys", Prompt: "user", JSON: true})
	if err != nil {
		t.Fatal(err)
	}
	if resp.Text != `{"findings": [], "summary": "ok"}` {
		t.Errorf("text = %q", resp.Text)
	}
	if resp.InputTokens != 10 || resp.OutputTokens != 5 || resp.ThoughtTokens != 7 || resp.Model != "flash" || resp.Calls != 1 {
		t.Errorf("usage = %+v", resp)
	}
	req := f.requests[0]
	if req.SystemInstruction == nil || req.SystemInstruction.Parts[0].Text != "sys" || req.Contents[0].Parts[0].Text != "user" {
		t.Errorf("request = %+v", req)
	}
	if req.GenerationConfig.ResponseMIMEType != "application/json" || req.GenerationConfig.Temperature != 0.2 {
		t.Errorf("generationConfig = %+v", req.GenerationConfig)
	}
	if f.keys[0] != "test-key" {
		t.Errorf("api key header = %q", f.keys[0])
	}
}

func TestGeminiNoKeyMakesNoRequest(t *testing.T) {
	f := &fakeGemini{}
	g, _ := newTestGemini(t, f)
	g.key = ""
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if !errors.Is(err, ErrNoGeminiKey) || !strings.Contains(err.Error(), "GEMINI_API_KEY") {
		t.Fatalf("err = %v", err)
	}
	if len(f.requests) != 0 {
		t.Fatal("a request was sent without a key")
	}
}

func TestGemini429WaitsTheServersRetryDelay(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 429, body: quotaBody}, {status: 200, body: okBody}}}
	g, sleeps := newTestGemini(t, f)
	resp, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err != nil {
		t.Fatal(err)
	}
	if len(f.requests) != 2 || resp.Calls != 2 {
		t.Errorf("requests = %d, calls = %d", len(f.requests), resp.Calls)
	}
	if want := []time.Duration{22 * time.Second}; !equalDurations(*sleeps, want) {
		t.Errorf("sleeps = %v, want %v", *sleeps, want)
	}
}

func TestGeminiRetryAfterHeaderWins(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 503, body: "overloaded", header: map[string]string{"Retry-After": "7"}}, {status: 200, body: okBody}}}
	g, sleeps := newTestGemini(t, f)
	if _, err := g.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	if want := []time.Duration{7 * time.Second}; !equalDurations(*sleeps, want) {
		t.Errorf("sleeps = %v, want %v", *sleeps, want)
	}
}

func TestGeminiBackoffDoublesWithoutAServerHint(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 429, body: "{}"}, {status: 429, body: "{}"}, {status: 200, body: okBody}}}
	g, sleeps := newTestGemini(t, f, WithGeminiRetries(3, 5*time.Second))
	if _, err := g.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	if want := []time.Duration{5 * time.Second, 10 * time.Second}; !equalDurations(*sleeps, want) {
		t.Errorf("sleeps = %v, want %v", *sleeps, want)
	}
}

func TestGemini429GivesUpAfterMaxRetries(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 429, body: quotaBody}}}
	g, _ := newTestGemini(t, f, WithGeminiRetries(2, time.Second))
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err == nil || len(f.requests) != 3 {
		t.Fatalf("err = %v after %d requests", err, len(f.requests))
	}
	for _, want := range []string{"HTTP 429", "after 2 retries", "RESOURCE_EXHAUSTED"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error %q lacks %q", err, want)
		}
	}
	if !IsTransient(err) {
		t.Error("a rate limit is transient")
	}
}

func TestGeminiClientErrorsAreNotRetried(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 400, body: "bad request"}}}
	g, sleeps := newTestGemini(t, f)
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err == nil || !strings.Contains(err.Error(), "HTTP 400") || !strings.Contains(err.Error(), "bad request") {
		t.Fatalf("err = %v", err)
	}
	if len(f.requests) != 1 || len(*sleeps) != 0 {
		t.Errorf("requests = %d, sleeps = %v", len(f.requests), *sleeps)
	}
}

func TestGeminiEmptyErrorBodyIsNamed(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 403, body: ""}}}
	g, _ := newTestGemini(t, f)
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err == nil || !strings.Contains(err.Error(), "<empty body>") {
		t.Fatalf("err = %v", err)
	}
}

func TestGeminiBlockedPromptIsSentAgain(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 200, body: blockedBody}, {status: 200, body: okBody}}}
	g, sleeps := newTestGemini(t, f)
	if _, err := g.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	if len(f.requests) != 2 || len(*sleeps) != 0 {
		t.Errorf("requests = %d, sleeps = %v (a block waits for nothing)", len(f.requests), *sleeps)
	}
	for i, r := range f.requests {
		if r.GenerationConfig.ThinkingConfig != nil {
			t.Errorf("request %d turned thinking off before the last retry", i)
		}
	}
}

const safetyStopBody = `{"candidates":[{"content":{"role":"model"},"finishReason":"SAFETY"}],"usageMetadata":{"promptTokenCount":83297}}`

// A safety stop (finishReason SAFETY, no parts) is retried like a prompt
// block, the last retry with thinking off.
func TestGeminiSafetyStopIsRetriedLikeABlock(t *testing.T) {
	stop := reply{status: 200, body: safetyStopBody}
	f := &fakeGemini{replies: []reply{stop, stop, {status: 200, body: okBody}}}
	g, sleeps := newTestGemini(t, f, WithGeminiBlockRetries(2, true))
	if _, err := g.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	if len(f.requests) != 3 || len(*sleeps) != 0 {
		t.Fatalf("requests = %d, sleeps = %v", len(f.requests), *sleeps)
	}
	for i, r := range f.requests {
		off := r.GenerationConfig.ThinkingConfig != nil && r.GenerationConfig.ThinkingConfig.ThinkingBudget == 0
		if off != (i == 2) {
			t.Errorf("request %d: thinking off = %v", i, off)
		}
	}
}

func TestGeminiSafetyStopGivesUp(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 200, body: safetyStopBody}}}
	g, _ := newTestGemini(t, f, WithGeminiBlockRetries(1, true))
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err == nil || len(f.requests) != 2 {
		t.Fatalf("err = %v after %d requests", err, len(f.requests))
	}
	if !errors.Is(err, ErrRefused) || !strings.Contains(err.Error(), "SAFETY") || !strings.Contains(err.Error(), "after 1 retries") {
		t.Errorf("err = %v", err)
	}
}

func TestGeminiBlockedPromptGivesUp(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 200, body: blockedBody}}}
	g, _ := newTestGemini(t, f, WithGeminiBlockRetries(2, true))
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err == nil || len(f.requests) != 3 {
		t.Fatalf("err = %v after %d requests", err, len(f.requests))
	}
	if !strings.Contains(err.Error(), "after 2 retries") || !strings.Contains(err.Error(), "blockReason") || !errors.Is(err, ErrRefused) {
		t.Errorf("err = %v", err)
	}
}

// Measured: the red-team prompt is blocked about half the time with thinking
// on and never with it off. Four retries by default, the last one without
// thinking.
func TestGeminiDefaultBlockRetriesEndWithThinkingOff(t *testing.T) {
	blocked := reply{status: 200, body: blockedBody}
	f := &fakeGemini{replies: []reply{blocked, blocked, blocked, blocked, {status: 200, body: okBody}}}
	g, _ := newTestGemini(t, f)
	if _, err := g.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	if len(f.requests) != 5 {
		t.Fatalf("requests = %d", len(f.requests))
	}
	for i, r := range f.requests {
		off := r.GenerationConfig.ThinkingConfig != nil && r.GenerationConfig.ThinkingConfig.ThinkingBudget == 0
		if off != (i == 4) {
			t.Errorf("request %d: thinking off = %v", i, off)
		}
	}
}

func TestGeminiThinkingStaysOnWhenTheFallbackIsDisabled(t *testing.T) {
	blocked := reply{status: 200, body: blockedBody}
	f := &fakeGemini{replies: []reply{blocked, blocked, {status: 200, body: okBody}}}
	g, _ := newTestGemini(t, f, WithGeminiBlockRetries(2, false))
	if _, err := g.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	for i, r := range f.requests {
		if r.GenerationConfig.ThinkingConfig != nil {
			t.Errorf("request %d turned thinking off", i)
		}
	}
}

func TestGeminiTimeoutNamesTheSetting(t *testing.T) {
	done := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-r.Context().Done():
		case <-done:
		}
	}))
	defer srv.Close()
	defer close(done)
	g := NewGemini("k", WithGeminiBaseURL(srv.URL), WithGeminiTimeout(20*time.Millisecond))
	_, err := g.Complete(context.Background(), Request{Prompt: "u"})
	if err == nil || !strings.Contains(err.Error(), "timed out") || !strings.Contains(err.Error(), "CODE_REVIEWER_GEMINI_TIMEOUT") || !IsTransient(err) {
		t.Fatalf("err = %v", err)
	}
}

func TestGeminiThinkingBudgetAndBlockFallback(t *testing.T) {
	// 1. ThinkingBudget == nil omits thinkingConfig on normal attempts.
	f1 := &fakeGemini{}
	g1, _ := newTestGemini(t, f1)
	if _, err := g1.Complete(context.Background(), Request{Prompt: "u"}); err != nil {
		t.Fatal(err)
	}
	if f1.requests[0].GenerationConfig.ThinkingConfig != nil || strings.Contains(f1.rawRequests[0], "thinkingConfig") {
		t.Errorf("expected nil ThinkingBudget to omit thinkingConfig, got %s", f1.rawRequests[0])
	}

	// 2. ThinkingBudget != nil serializes thinkingConfig and blockNoThinking overrides on final retry without mutating caller's int.
	blocked := reply{status: 200, body: blockedBody}
	cachedOK := reply{
		status: 200,
		body: `{"candidates":[{"content":{"parts":[{"text":"{\"findings\": [], \"summary\": \"ok\"}"}]},"finishReason":"STOP"}],` +
			`"usageMetadata":{"promptTokenCount":100,"candidatesTokenCount":20,"thoughtsTokenCount":15,"cachedContentTokenCount":80}}`,
	}
	f2 := &fakeGemini{replies: []reply{blocked, blocked, cachedOK}}
	g2, _ := newTestGemini(t, f2, WithGeminiBlockRetries(2, true))
	budget := 1024
	resp, err := g2.Complete(context.Background(), Request{Prompt: "u", ThinkingBudget: &budget})
	if err != nil {
		t.Fatal(err)
	}
	if budget != 1024 {
		t.Errorf("caller's ThinkingBudget variable was mutated to %d", budget)
	}
	if len(f2.requests) != 3 {
		t.Fatalf("requests = %d, want 3", len(f2.requests))
	}
	for i := 0; i < 2; i++ {
		tc := f2.requests[i].GenerationConfig.ThinkingConfig
		if tc == nil || tc.ThinkingBudget != 1024 || !strings.Contains(f2.rawRequests[i], `"thinkingConfig":{"thinkingBudget":1024}`) {
			t.Errorf("request %d: raw = %s", i, f2.rawRequests[i])
		}
	}
	tcFinal := f2.requests[2].GenerationConfig.ThinkingConfig
	if tcFinal == nil || tcFinal.ThinkingBudget != 0 || !strings.Contains(f2.rawRequests[2], `"thinkingConfig":{"thinkingBudget":0}`) {
		t.Errorf("final retry did not override thinkingBudget to 0: %s", f2.rawRequests[2])
	}
	if resp.InputTokens != 100 || resp.OutputTokens != 20 || resp.ThoughtTokens != 15 || resp.CacheReadTokens != 80 {
		t.Errorf("usage = %+v", resp)
	}
}

func equalDurations(a, b []time.Duration) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func TestGeminiReportsTheServedModel(t *testing.T) {
	f := &fakeGemini{replies: []reply{{status: 200, body: `{"modelVersion":"gemini-3.8-flash",` + okBody[1:]}}}
	g, _ := newTestGemini(t, f)
	resp, err := g.Complete(context.Background(), Request{Prompt: "p"})
	if err != nil {
		t.Fatal(err)
	}
	if resp.Model != "gemini-3.8-flash" {
		t.Errorf("model = %q, want the modelVersion the API reported", resp.Model)
	}
}

func TestGeminiCachedContentRequest(t *testing.T) {
	f := &fakeGemini{}
	g, _ := newTestGemini(t, f)
	if _, err := g.Complete(context.Background(), Request{System: "sys", Prompt: "suffix", CachedContent: "cachedContents/abc"}); err != nil {
		t.Fatal(err)
	}
	req := f.requests[0]
	if req.CachedContent != "cachedContents/abc" || req.SystemInstruction != nil || req.Contents[0].Parts[0].Text != "suffix" {
		t.Errorf("request = %+v; want the cache named, no system instruction (the cache holds it), the suffix only", req)
	}
}

func TestGeminiCacheRefusedIsErrCacheUnavailable(t *testing.T) {
	for _, rep := range []reply{
		{status: 404, body: `{"error":{"message":"not found"}}`},
		{status: 403, body: `{"error":{"message":"CachedContent not found (or permission denied)"}}`},
	} {
		f := &fakeGemini{replies: []reply{rep}}
		g, _ := newTestGemini(t, f)
		_, err := g.Complete(context.Background(), Request{Prompt: "p", CachedContent: "cachedContents/gone"})
		if !errors.Is(err, ErrCacheUnavailable) {
			t.Errorf("HTTP %d: err = %v, want ErrCacheUnavailable", rep.status, err)
		}
	}
	// Without a cache, a 400 is just an error.
	f := &fakeGemini{replies: []reply{{status: 400, body: `{"error":{"message":"bad"}}`}}}
	g, _ := newTestGemini(t, f)
	if _, err := g.Complete(context.Background(), Request{Prompt: "p"}); err == nil || errors.Is(err, ErrCacheUnavailable) {
		t.Errorf("err = %v", err)
	}
}

func TestGeminiCreateAndDeleteCache(t *testing.T) {
	var mu sync.Mutex
	var calls []string
	var created geminiCacheRequest
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		calls = append(calls, r.Method+" "+r.URL.Path)
		if r.Method == http.MethodPost {
			b, _ := io.ReadAll(r.Body)
			_ = json.Unmarshal(b, &created)
			io.WriteString(w, `{"name":"cachedContents/xyz","model":"models/flash","usageMetadata":{"totalTokenCount":9307}}`)
			return
		}
		io.WriteString(w, `{}`)
	}))
	t.Cleanup(srv.Close)
	g := NewGemini("k", WithGeminiBaseURL(srv.URL), WithGeminiModel("flash"))
	c, err := g.CreateCache(context.Background(), "sys", "prefix", 20*time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	if c.Name != "cachedContents/xyz" || c.Tokens != 9307 {
		t.Errorf("cache = %+v", c)
	}
	if created.Model != "models/flash" || created.TTL != "1200s" || created.SystemInstruction.Parts[0].Text != "sys" ||
		created.Contents[0].Role != "user" || created.Contents[0].Parts[0].Text != "prefix" {
		t.Errorf("create request = %+v", created)
	}
	if err := g.DeleteCache(context.Background(), c.Name); err != nil {
		t.Fatal(err)
	}
	if err := g.DeleteCache(context.Background(), "../models/flash"); err == nil {
		t.Error("deleted something that is not a cache")
	}
	want := []string{"POST /cachedContents", "DELETE /cachedContents/xyz"}
	if strings.Join(calls, ",") != strings.Join(want, ",") {
		t.Errorf("calls = %v, want %v", calls, want)
	}
}
