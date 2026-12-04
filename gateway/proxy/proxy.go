// Package proxy is the streaming reverse proxy between clients and
// OpenAI-compatible inference workers (vLLM, or the CPU mock worker).
//
// It is a hand-rolled copy loop rather than httputil.ReverseProxy because
// later weeks need hooks at four points: worker picked, first byte, stream
// end and failure (see docs/decisions/0002-hand-rolled-copy-loop.md).
//
// Timeout model (see docs/decisions/0003-streaming-timeouts.md):
//   - no whole-response write timeout and no http.Client.Timeout, because
//     either one kills long streams mid-generation;
//   - a request cap (default 10 min) on the upstream context;
//   - an upstream idle timer (default 60 s) reset on headers and every chunk;
//   - a per-write deadline (default 10 s) so a stalled client cannot pin a
//     goroutine and a worker slot forever.
package proxy

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// Worker is one upstream inference server.
type Worker struct {
	ID  string
	URL *url.URL
}

// Picker chooses a worker for a request. Week 1 uses StaticPicker; Week 2
// adds round-robin and least-request; Week 3 adds prefix-aware routing,
// which is why the already-read body is passed in.
type Picker interface {
	Pick(r *http.Request, body []byte) (*Worker, error)
}

// StaticPicker always returns the same worker.
type StaticPicker struct{ W *Worker }

// Pick implements Picker.
func (p StaticPicker) Pick(*http.Request, []byte) (*Worker, error) { return p.W, nil }

// Outcome is how a proxied request ended. It is logged on every request and
// is the label later used for metrics.
type Outcome string

const (
	OutcomeOK              Outcome = "ok"
	OutcomeBadRequest      Outcome = "bad_request"
	OutcomeNoWorker        Outcome = "no_worker"
	OutcomeClientCancelled Outcome = "client_cancelled"
	OutcomeUpstreamError   Outcome = "upstream_error"
	OutcomeUpstreamIdle    Outcome = "upstream_idle_timeout"
	OutcomeRequestTimeout  Outcome = "request_timeout"
	OutcomeClientWrite     Outcome = "client_write_error"
)

// RequestState is passed to hooks and logged when the request finishes.
type RequestState struct {
	ID          string
	Method      string
	Path        string
	Worker      *Worker
	Start       time.Time
	FirstByteAt time.Time // zero if no body byte was ever relayed
	Bytes       int64
	Status      int // status sent to the client (0 if none was sent)
	Outcome     Outcome
	// Truncated is true when a failure happened after the status line was
	// sent: the client only sees a stream without its final `data: [DONE]`.
	Truncated bool
	Err       error
}

// Hooks are optional callbacks. They run on the request goroutine, so they
// must be fast and must not block.
type Hooks struct {
	WorkerPicked func(*RequestState)
	FirstByte    func(*RequestState)
	StreamEnd    func(*RequestState) // always called exactly once
	Failure      func(*RequestState)
}

// Config holds the proxy's limits.
type Config struct {
	MaxBodyBytes   int64
	RequestTimeout time.Duration
	IdleTimeout    time.Duration
	WriteTimeout   time.Duration
	DialTimeout    time.Duration
}

// DefaultConfig returns the values verified in Week 1.
func DefaultConfig() Config {
	return Config{
		MaxBodyBytes:   8 << 20,
		RequestTimeout: 10 * time.Minute,
		IdleTimeout:    60 * time.Second,
		WriteTimeout:   10 * time.Second,
		DialTimeout:    5 * time.Second,
	}
}

// Proxy is an http.Handler that forwards requests to a picked worker and
// relays the response chunk by chunk.
type Proxy struct {
	cfg    Config
	picker Picker
	hooks  Hooks
	client *http.Client
	log    *slog.Logger
}

var (
	errRequestTimeout = errors.New("request timeout")
	errUpstreamIdle   = errors.New("upstream idle timeout")
)

// New builds a Proxy. log may be nil.
func New(cfg Config, picker Picker, hooks Hooks, log *slog.Logger) *Proxy {
	if log == nil {
		log = slog.New(slog.NewTextHandler(io.Discard, nil))
	}
	transport := &http.Transport{
		Proxy: nil, // workers are local; never route them through HTTP(S)_PROXY
		DialContext: (&net.Dialer{
			Timeout:   cfg.DialTimeout,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		MaxIdleConns:        256,
		MaxIdleConnsPerHost: 64,
		IdleConnTimeout:     90 * time.Second,
		// Transparent gzip would make the transport decompress and buffer;
		// SSE must pass through byte for byte.
		DisableCompression: true,
	}
	return &Proxy{
		cfg:    cfg,
		picker: picker,
		hooks:  hooks,
		// Timeout must stay 0: it would cap the whole streamed body.
		client: &http.Client{Transport: transport},
		log:    log,
	}
}

// ServeHTTP implements http.Handler.
func (p *Proxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	rs := &RequestState{
		ID:     requestID(r),
		Method: r.Method,
		Path:   r.URL.Path,
		Start:  time.Now(),
	}
	w.Header().Set("X-Request-ID", rs.ID)
	defer p.finish(rs)

	// The body is read into memory on purpose: Week 3 hashes the prompt
	// prefix and Week 5 retries on another worker before the first byte.
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, p.cfg.MaxBodyBytes))
	if err != nil {
		var tooBig *http.MaxBytesError
		status := http.StatusBadRequest
		if errors.As(err, &tooBig) {
			status = http.StatusRequestEntityTooLarge
		}
		p.fail(w, rs, status, OutcomeBadRequest, err)
		return
	}

	worker, err := p.picker.Pick(r, body)
	if err != nil || worker == nil {
		p.fail(w, rs, http.StatusServiceUnavailable, OutcomeNoWorker, err)
		return
	}
	rs.Worker = worker
	if p.hooks.WorkerPicked != nil {
		p.hooks.WorkerPicked(rs)
	}

	// Upstream context: cancelled when the client goes away, when the request
	// cap is hit, or when the upstream goes quiet for IdleTimeout.
	ctx, cancelReq := context.WithTimeoutCause(r.Context(), p.cfg.RequestTimeout, errRequestTimeout)
	defer cancelReq()
	ctx, cancelIdle := context.WithCancelCause(ctx)
	defer cancelIdle(nil)
	idle := time.AfterFunc(p.cfg.IdleTimeout, func() { cancelIdle(errUpstreamIdle) })
	defer idle.Stop()

	out, err := http.NewRequestWithContext(ctx, r.Method, targetURL(worker.URL, r.URL), bytes.NewReader(body))
	if err != nil {
		p.fail(w, rs, http.StatusInternalServerError, OutcomeUpstreamError, err)
		return
	}
	copyHeader(out.Header, r.Header)
	removeHopByHop(out.Header)
	out.Header.Set("X-Request-ID", rs.ID)
	out.ContentLength = int64(len(body))

	resp, err := p.client.Do(out)
	if err != nil {
		outcome, cause := p.classify(r.Context(), ctx, err)
		status := http.StatusBadGateway
		if outcome == OutcomeUpstreamIdle || outcome == OutcomeRequestTimeout {
			status = http.StatusGatewayTimeout
		}
		p.fail(w, rs, status, outcome, cause)
		return
	}
	defer resp.Body.Close()
	idle.Reset(p.cfg.IdleTimeout)

	removeHopByHop(resp.Header)
	copyHeader(w.Header(), resp.Header)
	w.Header().Set("X-Worker-ID", worker.ID)
	w.WriteHeader(resp.StatusCode)
	rs.Status = resp.StatusCode

	rc := http.NewResponseController(w)
	// Send the status line now so a streaming client knows it is connected
	// even while the worker is still in prefill.
	_ = rc.Flush()

	buf := make([]byte, 32<<10)
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			idle.Reset(p.cfg.IdleTimeout)
			if rs.FirstByteAt.IsZero() {
				rs.FirstByteAt = time.Now()
				if p.hooks.FirstByte != nil {
					p.hooks.FirstByte(rs)
				}
			}
			if err := rc.SetWriteDeadline(time.Now().Add(p.cfg.WriteTimeout)); err != nil && !errors.Is(err, http.ErrNotSupported) {
				p.truncate(rs, OutcomeClientWrite, err)
				return
			}
			if _, werr := w.Write(buf[:n]); werr != nil {
				outcome := OutcomeClientWrite
				if r.Context().Err() != nil {
					outcome = OutcomeClientCancelled
				}
				p.truncate(rs, outcome, werr)
				return
			}
			if ferr := rc.Flush(); ferr != nil {
				p.truncate(rs, OutcomeClientWrite, ferr)
				return
			}
			rs.Bytes += int64(n)
		}
		if rerr == io.EOF {
			rs.Outcome = OutcomeOK
			return
		}
		if rerr != nil {
			outcome, cause := p.classify(r.Context(), ctx, rerr)
			p.truncate(rs, outcome, cause)
			return
		}
	}
}

// classify turns an upstream error into an outcome, using the context cause
// to tell client cancellation, idle timeout and request timeout apart.
func (p *Proxy) classify(clientCtx, upstreamCtx context.Context, err error) (Outcome, error) {
	if clientCtx.Err() != nil {
		return OutcomeClientCancelled, context.Cause(clientCtx)
	}
	switch context.Cause(upstreamCtx) {
	case errUpstreamIdle:
		return OutcomeUpstreamIdle, errUpstreamIdle
	case errRequestTimeout:
		return OutcomeRequestTimeout, errRequestTimeout
	}
	return OutcomeUpstreamError, err
}

// fail handles errors before any status line was sent to the client.
func (p *Proxy) fail(w http.ResponseWriter, rs *RequestState, status int, outcome Outcome, err error) {
	rs.Outcome, rs.Err = outcome, err
	if outcome != OutcomeClientCancelled {
		rs.Status = status
		http.Error(w, http.StatusText(status), status)
	}
	if p.hooks.Failure != nil {
		p.hooks.Failure(rs)
	}
}

// truncate handles errors after the status line was sent. The only thing
// left to do is stop: the client detects it by the missing `data: [DONE]`.
func (p *Proxy) truncate(rs *RequestState, outcome Outcome, err error) {
	rs.Outcome, rs.Err, rs.Truncated = outcome, err, true
	if p.hooks.Failure != nil {
		p.hooks.Failure(rs)
	}
}

func (p *Proxy) finish(rs *RequestState) {
	if p.hooks.StreamEnd != nil {
		p.hooks.StreamEnd(rs)
	}
	attrs := []any{
		"request_id", rs.ID,
		"method", rs.Method,
		"path", rs.Path,
		"status", rs.Status,
		"outcome", string(rs.Outcome),
		"truncated", rs.Truncated,
		"bytes", rs.Bytes,
		"duration_ms", msSince(rs.Start, time.Now()),
	}
	if rs.Worker != nil {
		attrs = append(attrs, "worker", rs.Worker.ID)
	}
	if !rs.FirstByteAt.IsZero() {
		attrs = append(attrs, "ttfb_ms", msSince(rs.Start, rs.FirstByteAt))
	}
	// Never log request bodies: prompts may be private.
	if rs.Err != nil {
		attrs = append(attrs, "error", rs.Err.Error())
		p.log.Warn("request finished", attrs...)
		return
	}
	p.log.Info("request finished", attrs...)
}

func msSince(start, end time.Time) float64 {
	return float64(end.Sub(start).Microseconds()) / 1000
}

func targetURL(base, in *url.URL) string {
	u := *base
	u.Path = strings.TrimSuffix(base.Path, "/") + in.Path
	u.RawPath = ""
	u.RawQuery = in.RawQuery
	return u.String()
}

// requestID keeps a sane client-supplied X-Request-ID, else makes one.
func requestID(r *http.Request) string {
	if id := r.Header.Get("X-Request-ID"); id != "" && len(id) <= 128 && isPrintableASCII(id) {
		return id
	}
	var b [12]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

func isPrintableASCII(s string) bool {
	for i := 0; i < len(s); i++ {
		if s[i] < 0x21 || s[i] > 0x7e {
			return false
		}
	}
	return true
}

func copyHeader(dst, src http.Header) {
	for k, vs := range src {
		for _, v := range vs {
			dst.Add(k, v)
		}
	}
}

var hopByHop = []string{
	"Connection", "Proxy-Connection", "Keep-Alive", "Proxy-Authenticate",
	"Proxy-Authorization", "Te", "Trailer", "Transfer-Encoding", "Upgrade",
}

func removeHopByHop(h http.Header) {
	for _, f := range h.Values("Connection") {
		for _, name := range strings.Split(f, ",") {
			if name = strings.TrimSpace(name); name != "" {
				h.Del(name)
			}
		}
	}
	for _, name := range hopByHop {
		h.Del(name)
	}
}
