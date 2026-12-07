"""CPU-only stand-in for a vLLM OpenAI-compatible server."""

from mockworker.server import Config, Server, Stats

__all__ = ["Config", "Server", "Stats"]
