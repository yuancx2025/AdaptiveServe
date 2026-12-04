// Package mockworker is a CPU-only stand-in for a vLLM OpenAI-compatible
// server. It streams fake tokens with a configurable time to first token
// (TTFT) and inter-token latency (ITL), so the gateway, the benchmarks and
// CI can run without a GPU.
//
// Per-request overrides (headers), useful for tests and fault injection:
//
//	X-Mock-TTFT-Ms:    delay before the first token
//	X-Mock-ITL-Ms:     delay between tokens
//	X-Mock-Fail-After: abort the connection after N tokens (simulated crash)
package mockworker

import (
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// Config sets the default behaviour.
type Config struct {
	Model         string
	TTFT          time.Duration
	ITL           time.Duration
	DefaultTokens int
	MaxTokens     int
	FailAfter     int // 0 = never
}

// DefaultConfig gives latencies in the range of a small model on one GPU.
func DefaultConfig() Config {
	return Config{
		Model:         "mock-model",
		TTFT:          50 * time.Millisecond,
		ITL:           15 * time.Millisecond,
		DefaultTokens: 16,
		MaxTokens:     4096,
	}
}

// Stats counts requests by how they ended.
type Stats struct {
	Started, Completed, Cancelled, Failed int64
}

// Server is an http.Handler.
type Server struct {
	cfg                                   Config
	log                                   *slog.Logger
	mux                                   *http.ServeMux
	started, completed, cancelled, failed atomic.Int64
	seq                                   atomic.Int64
}

// New builds a Server. log may be nil.
func New(cfg Config, log *slog.Logger) *Server {
	if log == nil {
		log = slog.New(slog.NewTextHandler(io.Discard, nil))
	}
	s := &Server{cfg: cfg, log: log, mux: http.NewServeMux()}
	s.mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	s.mux.HandleFunc("GET /v1/models", s.models)
	s.mux.HandleFunc("GET /metrics", s.metrics)
	s.mux.HandleFunc("POST /v1/completions", func(w http.ResponseWriter, r *http.Request) { s.complete(w, r, false) })
	s.mux.HandleFunc("POST /v1/chat/completions", func(w http.ResponseWriter, r *http.Request) { s.complete(w, r, true) })
	return s
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) { s.mux.ServeHTTP(w, r) }

// Stats returns a snapshot of the counters.
func (s *Server) Stats() Stats {
	return Stats{s.started.Load(), s.completed.Load(), s.cancelled.Load(), s.failed.Load()}
}

type request struct {
	Model         string `json:"model"`
	MaxTokens     int    `json:"max_tokens"`
	Stream        bool   `json:"stream"`
	StreamOptions *struct {
		IncludeUsage bool `json:"include_usage"`
	} `json:"stream_options"`
}

type params struct {
	ttft, itl time.Duration
	failAfter int
}

func (s *Server) params(r *http.Request) params {
	p := params{ttft: s.cfg.TTFT, itl: s.cfg.ITL, failAfter: s.cfg.FailAfter}
	if v, err := strconv.Atoi(r.Header.Get("X-Mock-TTFT-Ms")); err == nil && v >= 0 {
		p.ttft = time.Duration(v) * time.Millisecond
	}
	if v, err := strconv.Atoi(r.Header.Get("X-Mock-ITL-Ms")); err == nil && v >= 0 {
		p.itl = time.Duration(v) * time.Millisecond
	}
	if v, err := strconv.Atoi(r.Header.Get("X-Mock-Fail-After")); err == nil && v >= 0 {
		p.failAfter = v
	}
	return p
}

func (s *Server) complete(w http.ResponseWriter, r *http.Request, chat bool) {
	var req request
	if err := json.NewDecoder(io.LimitReader(r.Body, 8<<20)).Decode(&req); err != nil {
		http.Error(w, `{"error":"invalid JSON body"}`, http.StatusBadRequest)
		return
	}
	n := req.MaxTokens
	if n <= 0 {
		n = s.cfg.DefaultTokens
	}
	if n > s.cfg.MaxTokens {
		n = s.cfg.MaxTokens
	}
	model := req.Model
	if model == "" {
		model = s.cfg.Model
	}
	p := s.params(r)
	id := fmt.Sprintf("mock-%d", s.seq.Add(1))
	s.started.Add(1)
	log := s.log.With("request_id", r.Header.Get("X-Request-ID"), "mock_id", id)

	if !req.Stream {
		if !sleep(r, p.ttft+time.Duration(n)*p.itl) {
			s.cancelled.Add(1)
			log.Info("cancelled before response")
			return
		}
		writeJSON(w, fullResponse(id, model, chat, n))
		s.completed.Add(1)
		return
	}

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)
	rc := http.NewResponseController(w)
	_ = rc.Flush()

	if !sleep(r, p.ttft) {
		s.cancelled.Add(1)
		log.Info("cancelled during prefill")
		return
	}
	for i := 0; i < n; i++ {
		if p.failAfter > 0 && i == p.failAfter {
			s.failed.Add(1)
			log.Warn("simulated crash", "after_tokens", i)
			// Abort without finishing the chunked body, like a dying process.
			panic(http.ErrAbortHandler)
		}
		if i > 0 && !sleep(r, p.itl) {
			s.cancelled.Add(1)
			log.Info("cancelled during decode", "tokens_sent", i)
			return
		}
		finish := ""
		if i == n-1 {
			finish = "length"
		}
		if err := writeEvent(w, rc, chunk(id, model, chat, i, finish)); err != nil {
			s.cancelled.Add(1)
			log.Info("client gone", "tokens_sent", i, "error", err)
			return
		}
	}
	if req.StreamOptions != nil && req.StreamOptions.IncludeUsage {
		_ = writeEvent(w, rc, usageChunk(id, model, chat, n))
	}
	_, _ = io.WriteString(w, "data: [DONE]\n\n")
	_ = rc.Flush()
	s.completed.Add(1)
}

// sleep waits for d or until the client goes away; it reports whether the
// full duration elapsed.
func sleep(r *http.Request, d time.Duration) bool {
	if d <= 0 {
		return r.Context().Err() == nil
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
		return true
	case <-r.Context().Done():
		return false
	}
}

func token(i int) string { return " tok" + strconv.Itoa(i) }

func object(chat, stream bool) string {
	switch {
	case chat && stream:
		return "chat.completion.chunk"
	case chat:
		return "chat.completion"
	default:
		return "text_completion"
	}
}

func usage(n int) map[string]int {
	return map[string]int{"prompt_tokens": 0, "completion_tokens": n, "total_tokens": n}
}

func chunk(id, model string, chat bool, i int, finish string) map[string]any {
	var fr any
	if finish != "" {
		fr = finish
	}
	choice := map[string]any{"index": 0, "finish_reason": fr}
	if chat {
		choice["delta"] = map[string]string{"content": token(i)}
	} else {
		choice["text"] = token(i)
		choice["logprobs"] = nil
	}
	return map[string]any{
		"id": id, "object": object(chat, true), "created": time.Now().Unix(),
		"model": model, "choices": []any{choice},
	}
}

func usageChunk(id, model string, chat bool, n int) map[string]any {
	return map[string]any{
		"id": id, "object": object(chat, true), "created": time.Now().Unix(),
		"model": model, "choices": []any{}, "usage": usage(n),
	}
}

func fullResponse(id, model string, chat bool, n int) map[string]any {
	var sb strings.Builder
	for i := 0; i < n; i++ {
		sb.WriteString(token(i))
	}
	choice := map[string]any{"index": 0, "finish_reason": "length"}
	if chat {
		choice["message"] = map[string]string{"role": "assistant", "content": sb.String()}
	} else {
		choice["text"] = sb.String()
		choice["logprobs"] = nil
	}
	return map[string]any{
		"id": id, "object": object(chat, false), "created": time.Now().Unix(),
		"model": model, "choices": []any{choice}, "usage": usage(n),
	}
}

func writeEvent(w http.ResponseWriter, rc *http.ResponseController, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintf(w, "data: %s\n\n", b); err != nil {
		return err
	}
	return rc.Flush()
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) models(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, map[string]any{
		"object": "list",
		"data":   []any{map[string]any{"id": s.cfg.Model, "object": "model", "owned_by": "adaptiveserve-mock"}},
	})
}

// metrics serves a few counters in Prometheus text format.
func (s *Server) metrics(w http.ResponseWriter, _ *http.Request) {
	st := s.Stats()
	w.Header().Set("Content-Type", "text/plain; version=0.0.4")
	fmt.Fprintf(w, "# TYPE mock_requests_total counter\n")
	fmt.Fprintf(w, "mock_requests_total{outcome=\"started\"} %d\n", st.Started)
	fmt.Fprintf(w, "mock_requests_total{outcome=\"completed\"} %d\n", st.Completed)
	fmt.Fprintf(w, "mock_requests_total{outcome=\"cancelled\"} %d\n", st.Cancelled)
	fmt.Fprintf(w, "mock_requests_total{outcome=\"failed\"} %d\n", st.Failed)
}
