package mockworker

import (
	"bufio"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func fastConfig() Config {
	c := DefaultConfig()
	c.TTFT, c.ITL = time.Millisecond, time.Millisecond
	return c
}

func TestStreamFormat(t *testing.T) {
	srv := httptest.NewServer(New(fastConfig(), nil))
	defer srv.Close()

	body := `{"model":"m","max_tokens":4,"stream":true,"stream_options":{"include_usage":true}}`
	resp, err := http.Post(srv.URL+"/v1/completions", "application/json", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if ct := resp.Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Fatalf("content-type = %q", ct)
	}

	var events []string
	sc := bufio.NewScanner(resp.Body)
	for sc.Scan() {
		if line, ok := strings.CutPrefix(sc.Text(), "data: "); ok {
			events = append(events, line)
		}
	}
	// 4 tokens + 1 usage chunk + [DONE]
	if len(events) != 6 || events[5] != "[DONE]" {
		t.Fatalf("events = %v", events)
	}
	var usage struct {
		Usage struct {
			CompletionTokens int `json:"completion_tokens"`
		} `json:"usage"`
	}
	if err := json.Unmarshal([]byte(events[4]), &usage); err != nil || usage.Usage.CompletionTokens != 4 {
		t.Fatalf("usage chunk = %s (err %v)", events[4], err)
	}
}

func TestNonStreamingChat(t *testing.T) {
	srv := httptest.NewServer(New(fastConfig(), nil))
	defer srv.Close()

	resp, err := http.Post(srv.URL+"/v1/chat/completions", "application/json", strings.NewReader(`{"max_tokens":3}`))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out struct {
		Object  string `json:"object"`
		Choices []struct {
			Message struct{ Content string } `json:"message"`
		} `json:"choices"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatal(err)
	}
	if out.Object != "chat.completion" || out.Choices[0].Message.Content != " tok0 tok1 tok2" {
		t.Fatalf("got %+v", out)
	}
}

func TestBadJSON(t *testing.T) {
	srv := httptest.NewServer(New(fastConfig(), nil))
	defer srv.Close()
	resp, err := http.Post(srv.URL+"/v1/completions", "application/json", strings.NewReader(`{`))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("status = %d", resp.StatusCode)
	}
}
