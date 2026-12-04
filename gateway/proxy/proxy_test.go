package proxy

import (
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"
)

// recorder collects RequestStates from the StreamEnd hook. The hook runs
// after the client may already have its response, so tests must wait.
type recorder struct {
	mu    sync.Mutex
	ended []*RequestState
}

func (r *recorder) add(rs *RequestState) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.ended = append(r.ended, rs)
}

func (r *recorder) waitFirst(t *testing.T) *RequestState {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		r.mu.Lock()
		if len(r.ended) > 0 {
			rs := r.ended[0]
			r.mu.Unlock()
			return rs
		}
		r.mu.Unlock()
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("StreamEnd hook was not called")
	return nil
}

func newTestProxy(t *testing.T, upstream http.Handler, mutate func(*Config)) (*httptest.Server, *recorder) {
	t.Helper()
	up := httptest.NewServer(upstream)
	t.Cleanup(up.Close)
	u, _ := url.Parse(up.URL)
	cfg := DefaultConfig()
	if mutate != nil {
		mutate(&cfg)
	}
	rec := &recorder{}
	gw := httptest.NewServer(New(cfg, StaticPicker{W: &Worker{ID: "w0", URL: u}}, Hooks{StreamEnd: rec.add}, nil))
	t.Cleanup(gw.Close)
	return gw, rec
}

func TestBodyTooLarge(t *testing.T) {
	gw, _ := newTestProxy(t, http.NotFoundHandler(), func(c *Config) { c.MaxBodyBytes = 10 })
	resp, err := http.Post(gw.URL+"/v1/completions", "application/json", strings.NewReader(strings.Repeat("x", 100)))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d, want 413", resp.StatusCode)
	}
}

func TestForwardsPathQueryBodyAndRequestID(t *testing.T) {
	var gotPath, gotQuery, gotBody, gotID, gotConn string
	up := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath, gotQuery, gotID = r.URL.Path, r.URL.RawQuery, r.Header.Get("X-Request-ID")
		gotConn = r.Header.Get("X-Hop")
		b, _ := io.ReadAll(r.Body)
		gotBody = string(b)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true}`)
	})
	gw, ended := newTestProxy(t, up, nil)

	req, _ := http.NewRequest(http.MethodPost, gw.URL+"/v1/completions?x=1", strings.NewReader(`{"prompt":"hi"}`))
	req.Header.Set("X-Request-ID", "abc-123")
	req.Header.Set("Connection", "X-Hop")
	req.Header.Set("X-Hop", "should-be-removed")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()

	if gotPath != "/v1/completions" || gotQuery != "x=1" || gotBody != `{"prompt":"hi"}` {
		t.Fatalf("upstream saw path=%q query=%q body=%q", gotPath, gotQuery, gotBody)
	}
	if gotID != "abc-123" || resp.Header.Get("X-Request-ID") != "abc-123" {
		t.Fatalf("request ID not propagated: upstream=%q response=%q", gotID, resp.Header.Get("X-Request-ID"))
	}
	if gotConn != "" {
		t.Fatalf("header named in Connection was forwarded: %q", gotConn)
	}
	if string(body) != `{"ok":true}` || resp.Header.Get("X-Worker-ID") != "w0" {
		t.Fatalf("bad response: body=%q worker=%q", body, resp.Header.Get("X-Worker-ID"))
	}
	if rs := ended.waitFirst(t); rs.Outcome != OutcomeOK {
		t.Fatalf("outcome = %s, want ok", rs.Outcome)
	}
}

func TestUpstreamDownIs502(t *testing.T) {
	u, _ := url.Parse("http://127.0.0.1:1") // nothing listens on port 1
	gw := httptest.NewServer(New(DefaultConfig(), StaticPicker{W: &Worker{ID: "dead", URL: u}}, Hooks{}, nil))
	defer gw.Close()
	resp, err := http.Post(gw.URL+"/v1/completions", "application/json", strings.NewReader(`{}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502", resp.StatusCode)
	}
}

func TestRequestTimeoutBeforeHeadersIs504(t *testing.T) {
	up := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Drain the body so net/http starts watching for the connection to
		// close; otherwise r.Context() is not cancelled when the proxy gives up.
		_, _ = io.Copy(io.Discard, r.Body)
		select {
		case <-time.After(5 * time.Second):
		case <-r.Context().Done():
		}
	})
	gw, ended := newTestProxy(t, up, func(c *Config) { c.RequestTimeout = 200 * time.Millisecond })
	resp, err := http.Post(gw.URL+"/v1/completions", "application/json", strings.NewReader(`{}`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusGatewayTimeout {
		t.Fatalf("status = %d, want 504", resp.StatusCode)
	}
	if got := ended.waitFirst(t).Outcome; got != OutcomeRequestTimeout {
		t.Fatalf("outcome = %s, want %s", got, OutcomeRequestTimeout)
	}
}

func TestTargetURLJoinsBasePath(t *testing.T) {
	base, _ := url.Parse("http://w:8000/prefix/")
	in, _ := url.Parse("/v1/completions?a=b")
	if got, want := targetURL(base, in), "http://w:8000/prefix/v1/completions?a=b"; got != want {
		t.Fatalf("targetURL = %q, want %q", got, want)
	}
}
