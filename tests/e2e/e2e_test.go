// Package e2e runs the gateway in front of the mock worker over real TCP
// sockets and checks the Week 1 streaming contract:
//
//  1. chunks reach the client as they are produced (no buffering);
//  2. a client disconnect cancels the worker's generation;
//  3. a worker crash mid-stream truncates the stream (no [DONE]);
//  4. a silent worker is cut off by the idle timer;
//  5. long streams survive the server's ReadTimeout (WriteTimeout stays 0).
package e2e

import (
	"bufio"
	"context"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"

	"adaptiveserve/gateway/proxy"
	"adaptiveserve/mockworker"
)

type stack struct {
	gateway string
	mock    *mockworker.Server
}

func newStack(t *testing.T, mutate func(*proxy.Config)) stack {
	t.Helper()
	mcfg := mockworker.DefaultConfig()
	mcfg.TTFT, mcfg.ITL = 20*time.Millisecond, 10*time.Millisecond
	mock := mockworker.New(mcfg, nil)
	up := httptest.NewServer(mock)
	t.Cleanup(up.Close)

	u, _ := url.Parse(up.URL)
	cfg := proxy.DefaultConfig()
	if mutate != nil {
		mutate(&cfg)
	}
	p := proxy.New(cfg, proxy.StaticPicker{W: &proxy.Worker{ID: "mock-0", URL: u}}, proxy.Hooks{}, nil)

	// Same server settings as cmd/gateway, but with a short ReadTimeout to
	// prove it does not cut off streams that outlive it.
	gw := httptest.NewUnstartedServer(p)
	gw.Config.ReadHeaderTimeout = 10 * time.Second
	gw.Config.ReadTimeout = 300 * time.Millisecond
	gw.Config.WriteTimeout = 0
	gw.Start()
	t.Cleanup(gw.Close)
	return stack{gateway: gw.URL, mock: mock}
}

type event struct {
	data string
	at   time.Time
}

// stream posts a streaming completion and returns the SSE data events, the
// response status, and the read error that ended the stream (nil on clean EOF).
func stream(t *testing.T, ctx context.Context, gw string, maxTokens int, hdr map[string]string, stopAfter int) ([]event, int, error) {
	t.Helper()
	body := `{"model":"mock","stream":true,"max_tokens":` + strconv.Itoa(maxTokens) + `}`
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, gw+"/v1/completions", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("request failed: %v", err)
	}
	defer resp.Body.Close()

	var events []event
	sc := bufio.NewScanner(resp.Body)
	for sc.Scan() {
		if d, ok := strings.CutPrefix(sc.Text(), "data: "); ok {
			events = append(events, event{d, time.Now()})
			if stopAfter > 0 && len(events) == stopAfter {
				return events, resp.StatusCode, nil
			}
		}
	}
	return events, resp.StatusCode, sc.Err()
}

func TestStreamsIncrementally(t *testing.T) {
	s := newStack(t, nil)
	hdr := map[string]string{"X-Mock-ITL-Ms": "60"}
	events, status, err := stream(t, context.Background(), s.gateway, 5, hdr, 0)
	if err != nil || status != 200 {
		t.Fatalf("status=%d err=%v", status, err)
	}
	if len(events) != 6 || events[len(events)-1].data != "[DONE]" {
		t.Fatalf("want 5 tokens + [DONE], got %d events", len(events))
	}
	// 5 tokens 60 ms apart: if the proxy buffered, they would arrive together.
	if spread := events[4].at.Sub(events[0].at); spread < 180*time.Millisecond {
		t.Fatalf("tokens arrived within %v; the proxy is buffering", spread)
	}
}

func TestClientCancelStopsWorker(t *testing.T) {
	s := newStack(t, nil)
	ctx, cancel := context.WithCancel(context.Background())
	events, _, _ := stream(t, ctx, s.gateway, 1000, nil, 3)
	cancel()
	if len(events) != 3 {
		t.Fatalf("got %d events before cancelling", len(events))
	}
	waitFor(t, 2*time.Second, func() bool { return s.mock.Stats().Cancelled == 1 })
	if st := s.mock.Stats(); st.Completed != 0 {
		t.Fatalf("worker finished a cancelled request: %+v", st)
	}
}

func TestWorkerCrashTruncatesStream(t *testing.T) {
	s := newStack(t, nil)
	events, status, _ := stream(t, context.Background(), s.gateway, 10, map[string]string{"X-Mock-Fail-After": "3"}, 0)
	if status != 200 {
		t.Fatalf("status = %d, want 200 (headers were already sent)", status)
	}
	if len(events) != 3 {
		t.Fatalf("got %d events, want 3", len(events))
	}
	for _, e := range events {
		if e.data == "[DONE]" {
			t.Fatal("truncated stream must not end with [DONE]")
		}
	}
}

func TestIdleTimeoutCancelsSilentWorker(t *testing.T) {
	s := newStack(t, func(c *proxy.Config) { c.IdleTimeout = 200 * time.Millisecond })
	start := time.Now()
	events, status, _ := stream(t, context.Background(), s.gateway, 4, map[string]string{"X-Mock-TTFT-Ms": "3000"}, 0)
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Fatalf("idle timer did not fire: request took %v", elapsed)
	}
	if status != 200 || len(events) != 0 {
		t.Fatalf("status=%d events=%d, want 200 and an empty truncated stream", status, len(events))
	}
	waitFor(t, 2*time.Second, func() bool { return s.mock.Stats().Cancelled == 1 })
}

func TestLongStreamOutlivesReadTimeout(t *testing.T) {
	s := newStack(t, nil) // ReadTimeout is 300 ms in newStack
	events, status, err := stream(t, context.Background(), s.gateway, 8, map[string]string{"X-Mock-ITL-Ms": "100"}, 0)
	if err != nil || status != 200 || len(events) != 9 || events[8].data != "[DONE]" {
		t.Fatalf("status=%d events=%d err=%v; a ~800 ms stream must complete", status, len(events), err)
	}
}

func waitFor(t *testing.T, d time.Duration, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(d)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("condition not met in time")
}
