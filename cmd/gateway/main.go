// Command gateway runs the AdaptiveServe streaming proxy.
//
//	go run ./cmd/gateway -listen 127.0.0.1:8080 -upstream http://127.0.0.1:8000
package main

import (
	"context"
	"errors"
	"flag"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"syscall"
	"time"

	"adaptiveserve/gateway/proxy"
)

func main() {
	cfg := proxy.DefaultConfig()
	listen := flag.String("listen", "127.0.0.1:8080", "address to listen on")
	upstream := flag.String("upstream", "http://127.0.0.1:8000", "worker base URL (vLLM or mockworker)")
	workerID := flag.String("worker-id", "worker-0", "worker ID used in logs and X-Worker-ID")
	flag.DurationVar(&cfg.RequestTimeout, "request-timeout", cfg.RequestTimeout, "cap on one request, streaming included")
	flag.DurationVar(&cfg.IdleTimeout, "idle-timeout", cfg.IdleTimeout, "cancel upstream after this long without bytes")
	flag.DurationVar(&cfg.WriteTimeout, "write-timeout", cfg.WriteTimeout, "deadline for each write to the client")
	flag.Parse()

	log := slog.New(slog.NewJSONHandler(os.Stderr, nil)).With("component", "gateway")
	u, err := url.Parse(*upstream)
	if err != nil || u.Scheme == "" || u.Host == "" {
		log.Error("invalid -upstream", "value", *upstream)
		os.Exit(2)
	}

	p := proxy.New(cfg, proxy.StaticPicker{W: &proxy.Worker{ID: *workerID, URL: u}}, proxy.Hooks{}, log)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.Handle("/v1/", p)

	srv := &http.Server{
		Addr:              *listen,
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       30 * time.Second, // safe: cleared once the body is read
		WriteTimeout:      0,                // must stay 0, see docs/decisions/0003
		IdleTimeout:       120 * time.Second,
	}

	// Slurm sends SIGTERM when a job ends; drain streams for up to 30 s.
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
	}()

	log.Info("listening", "addr", *listen, "upstream", u.String())
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Error("server failed", "error", err)
		os.Exit(1)
	}
}
