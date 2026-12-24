"""Token counting for context budgets (Stage 3.8.5).

The downstream language model is not chosen yet (``LLM_MODEL`` is unset), so its tokenizer cannot
be used. ``CONTEXT_TOKENIZER`` names the counter:

* ``tiktoken/cl100k_base`` (default): the bundled, checksum-verified BPE of
  ``app.modules.chunking.tokenizer``. Exact for that vocabulary, offline.
* ``huggingface/<repo>[@<revision>]``: a model's own tokenizer, read from the local Hugging Face
  cache only (the API never downloads). Use it once the downstream model is known.
* ``estimate``: a conservative estimate, see ``EstimatingCounter``.

When the named tokenizer cannot be loaded, ``CONTEXT_TOKENIZER_FALLBACK`` decides between the
estimate (reported as ``estimated``) and an explicit ``tokenizer_unavailable`` context.
"""

import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from app.core.config import Settings
from app.modules.chunking.tokenizer import Tokenizer, TokenizerUnavailable, load_tokenizer

logger = logging.getLogger(__name__)

ESTIMATE = "estimate"
_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_WHITESPACE = re.compile(r"\s+")
# A sentence ends with . ! or ? (optionally a closing quote or bracket) before whitespace.
_SENTENCE_END = re.compile(r"[.!?][\"')\]]?(?=\s)")


class TokenCounter(Protocol):
    name: str
    estimated: bool

    def count(self, text: str) -> int: ...


@dataclass(frozen=True, slots=True)
class EstimatingCounter:
    """Estimate: one token per ``chars_per_token`` ASCII characters (rounded up) plus one token per
    non-ASCII character. English BPE vocabularies average about four characters per token, so the
    default of three over-counts English text: a budget respected by the estimate is normally
    respected by the real tokenizer too. It is still an estimate, never a guarantee."""

    chars_per_token: float = 3.0
    name: str = ESTIMATE
    estimated: bool = True

    def count(self, text: str) -> int:
        non_ascii = len(_NON_ASCII.findall(text))
        return math.ceil((len(text) - non_ascii) / self.chars_per_token) + non_ascii


@dataclass(frozen=True, slots=True)
class TokenizerCounter:
    tokenizer: Tokenizer
    estimated: bool = False

    @property
    def name(self) -> str:
        return self.tokenizer.name

    def count(self, text: str) -> int:
        return self.tokenizer.count(text)


def estimating_counter(settings: Settings) -> EstimatingCounter:
    return EstimatingCounter(chars_per_token=settings.CONTEXT_ESTIMATE_CHARS_PER_TOKEN)


def resolve_counter(settings: Settings) -> TokenCounter | None:
    """The configured counter; the estimate when it cannot be loaded and fallback is allowed;
    otherwise None."""
    name = settings.CONTEXT_TOKENIZER
    if name == ESTIMATE:
        return estimating_counter(settings)
    try:
        return TokenizerCounter(
            load_tokenizer(name, cache_dir=settings.EMBEDDING_CACHE_DIR, allow_download=False)
        )
    except TokenizerUnavailable:
        if settings.CONTEXT_TOKENIZER_FALLBACK:
            logger.warning("context.tokenizer_unavailable fallback=estimate")
            return estimating_counter(settings)
        logger.warning("context.tokenizer_unavailable fallback=none")
        return None


def best_cut(text: str, fits: Callable[[str], bool]) -> int:
    """The end of the longest prefix of ``text`` that ``fits`` (0: none), cut after a sentence
    when that keeps at least half of what fits, otherwise after a word; inside a word only when
    not even the first word fits. The prefix never ends with whitespace.

    Binary search assumes a longer prefix never has fewer tokens, which holds for practical
    tokenizers but is not guaranteed; callers re-count the final text, so the budget holds anyway.
    """
    word_cuts = [m.start() for m in _WHITESPACE.finditer(text) if m.start() > 0] + [len(text.rstrip())]
    best = _largest(word_cuts, lambda end: fits(text[:end]))
    if best == 0:  # not even one word: cut inside it
        return _largest(list(range(1, word_cuts[0] + 1)), lambda end: fits(text[:end]))
    # One character past ``best``, so that a sentence ending exactly there is seen.
    sentences = [m.end() for m in _SENTENCE_END.finditer(text, 0, min(len(text), best + 1))]
    if best < len(text.rstrip()) and sentences and sentences[-1] >= best / 2:
        return sentences[-1]
    return best


def _largest(cuts: list[int], fits: Callable[[int], bool]) -> int:
    lo, hi, found = 0, len(cuts) - 1, 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if fits(cuts[mid]):
            found, lo = cuts[mid], mid + 1
        else:
            hi = mid - 1
    return found
