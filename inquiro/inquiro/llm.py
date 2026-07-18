"""The LLM client interface.

Clients are deliberately thin: they take a system + user prompt and return
raw text. Prompt construction and response parsing live in the application,
so every provider behaves identically. Concrete clients (Anthropic, OpenAI,
Ollama, llama.cpp, ...) live in the applications that use them.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass


class LLMError(RuntimeError):
    """Raised when an LLM call cannot be made or fails."""


@dataclass
class LLMUsage:
    """Accumulated token/call counts for one client instance."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def add(self, other: "LLMUsage") -> None:
        self.calls += other.calls
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens


class LLMClient(abc.ABC):
    name: str = "base"

    @abc.abstractmethod
    def complete(self, system: str, user: str) -> str:
        """Return the model's text response to (system, user)."""

    @property
    @abc.abstractmethod
    def model_id(self) -> str:
        """The resolved model identifier, for display."""

    # --- resilience + cost accounting (opt-in helpers) ----------------------

    @property
    def usage(self) -> LLMUsage:
        """Token/call totals recorded so far (zeros if the concrete
        client never reports usage)."""
        u = getattr(self, "_usage", None)
        if u is None:
            u = LLMUsage()
            self._usage = u
        return u

    def record_usage(self, prompt_tokens: int = 0,
                     completion_tokens: int = 0) -> None:
        """Called by concrete clients after a successful completion.
        Deliberately tolerant — absent/None counts become zeros."""
        u = self.usage
        u.calls += 1
        u.prompt_tokens += int(prompt_tokens or 0)
        u.completion_tokens += int(completion_tokens or 0)

    def complete_with_retry(self, system: str, user: str, *,
                            retries: int = 1, backoff: float = 2.0,
                            sleep=None) -> str:
        """``complete`` with simple exponential backoff on ``LLMError``.

        A flaky local server restarting mid-investigation shouldn't
        degrade an agent when one retry would save the call. ``sleep``
        is injectable for tests; the default resolves ``time.sleep``
        late so monkeypatching works.
        """
        last: LLMError | None = None
        for attempt in range(retries + 1):
            try:
                return self.complete(system, user)
            except LLMError as exc:
                last = exc
                if attempt < retries:
                    (sleep or time.sleep)(backoff * (2 ** attempt))
        raise last  # type: ignore[misc]
