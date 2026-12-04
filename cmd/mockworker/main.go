// Command mockworker runs the CPU-only fake inference server.
//
//	go run ./cmd/mockworker -listen 127.0.0.1:8000 -ttft 200ms -itl 20ms
package main

import (
	"context"
	"errors"
	"flag"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"adaptiveserve/mockworker"
)

func main() {
	cfg := mockworker.DefaultConfig()
	listen := flag.String("listen", "127.0.0.1:8000", "address to listen on")
	flag.StringVar(&cfg.Model, "model", cfg.Model, "model name to report")
	flag.DurationVar(&cfg.TTFT, "ttft", cfg.TTFT, "delay before the first token")
	flag.DurationVar(&cfg.ITL, "itl", cfg.ITL, "delay between tokens")
	flag.IntVar(&cfg.DefaultTokens, "tokens", cfg.DefaultTokens, "tokens when max_tokens is unset")
	flag.IntVar(&cfg.FailAfter, "fail-after", 0, "abort every stream after N tokens (0 = never)")
	flag.Parse()

	log := slog.New(slog.NewJSONHandler(os.Stderr, nil)).With("component", "mockworker")
	srv := &http.Server{
		Addr:              *listen,
		Handler:           mockworker.New(cfg, log),
		ReadHeaderTimeout: 10 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	go func() {
		<-ctx.Done()
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
	}()

	log.Info("listening", "addr", *listen, "ttft", cfg.TTFT.String(), "itl", cfg.ITL.String())
	if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Error("server failed", "error", err)
		os.Exit(1)
	}
}
