"""Exact token counting for chunk sizes. Two tokenizers, chosen by name (recorded on every
chunking run and part of its configuration hash):

* ``tiktoken/cl100k_base``: the default. Fast, exact BPE (Rust core, MIT). Its vocabulary file
  is bundled (``data/cl100k_base.tiktoken``) and verified against tiktoken's published SHA-256,
  so it never downloads anything (tests use it).
* ``huggingface/<repo>[@<revision>]``: the tokenizer of a Hugging Face model (e.g.
  ``huggingface/BAAI/bge-m3``), so chunk sizes are counted in the embedding model's own tokens.
  Only its ``tokenizer.json`` is fetched from the Hugging Face Hub (lazily, in the chunking
  worker, cached locally; offline mode reads the cache only). Never loaded by the API.
"""

import hashlib
import os
import re
import threading
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import tiktoken
from tiktoken.load import load_tiktoken_bpe

from app.core.config import HF_SEGMENT

TOKENIZER_NAME = "tiktoken/cl100k_base"
_DATA = Path(__file__).parent / "data" / "cl100k_base.tiktoken"
# Published by tiktoken (tiktoken_ext.openai_public.cl100k_base).
_EXPECTED_SHA256 = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
_PATTERN = (
    r"""'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+| ?[^\s\p{L}\p{N}]++[\r\n]*+"""
    r"""|\s++$|\s*[\r\n]|\s+(?!\S)|\s"""
)
_SPECIAL = {
    "<|endoftext|>": 100257,
    "<|fim_prefix|>": 100258,
    "<|fim_middle|>": 100259,
    "<|fim_suffix|>": 100260,
    "<|endofprompt|>": 100276,
}


class Tokenizer(Protocol):
    name: str

    def count(self, text: str) -> int: ...

    def split_ranges(self, text: str, max_tokens: int) -> list[tuple[int, int]]: ...


class TokenizerUnavailable(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class TiktokenTokenizer:
    """Exact token counts. Special-token strings in documents are counted as ordinary text
    (``disallowed_special=()``): untrusted text can never inject control tokens."""

    name = TOKENIZER_NAME

    def __init__(self, encoding: tiktoken.Encoding):
        self._encoding = encoding

    def count(self, text: str) -> int:
        return len(self._encoding.encode(text, disallowed_special=()))

    def split_ranges(self, text: str, max_tokens: int) -> list[tuple[int, int]]:
        """Last-resort split of one oversized sentence into character ranges of at most
        ``max_tokens`` tokens each, cut where a token starts (never inside a character).

        Re-encoding a slice can give more tokens than the slice had inside the longer text
        (BPE merges differ at the edges, multi-byte characters span tokens), so every range is
        verified with a real count: the largest token-start cut that still fits is chosen."""
        tokens = self._encoding.encode(text, disallowed_special=())
        if len(tokens) <= max_tokens:
            return [(0, len(text))] if text else []
        _, offsets = self._encoding.decode_with_offsets(tokens)
        return greedy_ranges(text, offsets, self.count, max_tokens)


def greedy_ranges(
    text: str, token_starts: list[int], count: Callable[[str], int], max_tokens: int
) -> list[tuple[int, int]]:
    """Cut ``text`` only where a token starts, taking for each range the largest cut whose
    real (re-encoded) count still fits ``max_tokens``. Re-encoding a slice can give more tokens
    than the slice had inside the longer text (BPE merges differ at the edges, multi-byte
    characters span tokens), so every range is verified."""
    cuts = sorted({o for o in token_starts if 0 < o < len(text)} | {len(text)})
    ranges: list[tuple[int, int]] = []
    start, first = 0, 0  # first: index of the first cut after ``start``
    while start < len(text):
        lo, hi, best = first, len(cuts) - 1, first
        while lo <= hi:
            mid = (lo + hi) // 2
            if count(text[start : cuts[mid]]) <= max_tokens:
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        ranges.append((start, cuts[best]))
        start, first = cuts[best], best + 1
    return ranges


@lru_cache(maxsize=1)
def get_tokenizer() -> TiktokenTokenizer:
    try:
        data = _DATA.read_bytes()
    except OSError as exc:  # pragma: no cover - packaging error
        raise TokenizerUnavailable("The bundled tokenizer vocabulary is missing.") from exc
    if hashlib.sha256(data).hexdigest() != _EXPECTED_SHA256:
        raise TokenizerUnavailable("The bundled tokenizer vocabulary failed its checksum.")
    ranks = load_tiktoken_bpe(str(_DATA), expected_hash=_EXPECTED_SHA256)
    encoding = tiktoken.Encoding(
        name="cl100k_base", pat_str=_PATTERN, mergeable_ranks=ranks, special_tokens=_SPECIAL
    )
    return TiktokenTokenizer(encoding)


# --- Hugging Face tokenizers -------------------------------------------------------------------

HF_PREFIX = "huggingface/"
_HF_NAME = re.compile(rf"^huggingface/(?P<repo>{HF_SEGMENT}/{HF_SEGMENT})(?:@(?P<revision>{HF_SEGMENT}))?$")


class HuggingFaceTokenizer:
    """Counts with a Hugging Face ``tokenizers`` tokenizer (the model's ``tokenizer.json``).
    Chunk sizes exclude special tokens (the embedding worker counts them separately)."""

    def __init__(self, name: str, tokenizer: Any):
        self.name = name
        tokenizer.no_truncation()  # never cut text while counting
        tokenizer.no_padding()
        self._tokenizer = tokenizer
        self._lock = threading.Lock()  # ``tokenizers`` objects are not documented thread-safe

    def count(self, text: str) -> int:
        with self._lock:
            return len(self._tokenizer.encode(text, add_special_tokens=False).ids)

    def split_ranges(self, text: str, max_tokens: int) -> list[tuple[int, int]]:
        with self._lock:
            encoding = self._tokenizer.encode(text, add_special_tokens=False)
        if len(encoding.ids) <= max_tokens:
            return [(0, len(text))] if text else []
        return greedy_ranges(text, [start for start, _ in encoding.offsets], self.count, max_tokens)


def parse_hf_name(name: str) -> tuple[str, str | None]:
    match = _HF_NAME.match(name)
    if match is None:
        raise TokenizerUnavailable(f"Not a Hugging Face tokenizer name: {name!r}.")
    return match["repo"], match["revision"]


def hf_tokenizer_name(model: str, revision: str | None) -> str:
    return f"{HF_PREFIX}{model}" + (f"@{revision}" if revision else "")


def _load_hf(name: str, cache_dir: str | None, allow_download: bool) -> HuggingFaceTokenizer:
    repo, revision = parse_hf_name(name)
    try:
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer as HfTokenizer
    except ImportError as exc:  # pragma: no cover - installation error
        raise TokenizerUnavailable("huggingface_hub and tokenizers are not installed.") from exc
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    try:
        path = hf_hub_download(
            repo_id=repo,
            filename="tokenizer.json",
            revision=revision,
            cache_dir=cache_dir,
            local_files_only=not allow_download,
        )
    except Exception as exc:  # hub errors (offline, not found, network) differ between versions
        raise TokenizerUnavailable(
            f"The tokenizer of {repo} could not be loaded ({type(exc).__name__}).",
            retryable=allow_download,  # a download may succeed later; a missing cache will not
        ) from exc
    return HuggingFaceTokenizer(name, HfTokenizer.from_file(path))


_LOADED: dict[str, Tokenizer] = {}
_LOAD_LOCK = threading.Lock()


def load_tokenizer(name: str, *, cache_dir: str | None = None, allow_download: bool = True) -> Tokenizer:
    """The tokenizer for a recorded name, loaded once per process (thread-safe)."""
    if name == TOKENIZER_NAME:
        return get_tokenizer()
    with _LOAD_LOCK:
        if name not in _LOADED:
            if not name.startswith(HF_PREFIX):
                raise TokenizerUnavailable(f"Unknown tokenizer {name!r}.")
            _LOADED[name] = _load_hf(name, cache_dir, allow_download)
        return _LOADED[name]
