"""Stage 3.6 chunk tokenizers: the Hugging Face adapter and the name -> tokenizer loader.

A tiny word-level tokenizer is built in memory (``tokenizers`` library): no download.
"""

import itertools
from pathlib import Path
from typing import Any

import huggingface_hub
import pytest
from tokenizers import Tokenizer, models, pre_tokenizers, processors

from app.modules.chunking import tokenizer as tokenizer_module
from app.modules.chunking.chunker import StructureChunker
from app.modules.chunking.config import ChunkingConfig
from app.modules.chunking.tokenizer import (
    TOKENIZER_NAME,
    HuggingFaceTokenizer,
    TokenizerUnavailable,
    get_tokenizer,
    load_tokenizer,
    parse_hf_name,
)
from app.modules.extraction.types import InputFormat, Section, SectionKind

WORDS = "the coach explains one practice for reader sentence and a of in to".split()


def tiny() -> Tokenizer:
    vocab = {"[UNK]": 0, "<s>": 1, "</s>": 2} | {w: i + 3 for i, w in enumerate(WORDS)}
    tok = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.post_processor = processors.TemplateProcessing(
        single="<s> $A </s>", special_tokens=[("<s>", 1), ("</s>", 2)]
    )
    tok.enable_truncation(4)  # must be switched off by the adapter
    return tok


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    tokenizer_module._LOADED.clear()
    yield
    tokenizer_module._LOADED.clear()


def test_counts_exclude_special_tokens_and_never_truncate() -> None:
    tok = HuggingFaceTokenizer("huggingface/test/tiny", tiny())
    assert tok.count("") == 0
    assert tok.count("the coach explains one practice for the reader") == 8  # truncation was 4
    assert tok.count("the coach, unknownword!") == 5  # punctuation and unknowns are tokens too


def test_split_ranges_cut_only_at_token_starts_within_the_limit() -> None:
    tok = HuggingFaceTokenizer("huggingface/test/tiny", tiny())
    text = " ".join(itertools.islice(itertools.cycle(WORDS), 50))
    ranges = tok.split_ranges(text, 7)
    assert ranges[0][0] == 0 and ranges[-1][1] == len(text)
    assert all(b == c for (_, b), (c, _) in itertools.pairwise(ranges))
    assert all(tok.count(text[a:b]) <= 7 for a, b in ranges)
    assert all(a == 0 or text[a - 1] == " " for a, _ in ranges)  # never inside a word
    assert tok.split_ranges("the coach", 7) == [(0, 9)] and tok.split_ranges("", 7) == []


def test_the_chunker_runs_on_a_hugging_face_tokenizer() -> None:
    tok = HuggingFaceTokenizer("huggingface/test/tiny", tiny())
    config = ChunkingConfig(
        target_tokens=50, max_tokens=64, min_tokens=20, overlap_tokens=10, parent_max_tokens=0,
        tokenizer="huggingface/test/tiny",
    )  # fmt: skip
    sentence = "the coach explains one practice for the reader."
    sections = [Section(SectionKind.HEADING, "the coach", level=1)] + [
        Section(SectionKind.PARAGRAPH, " ".join([sentence] * 6)) for _ in range(3)
    ]
    plan = StructureChunker(config, tok).plan(sections, InputFormat.HTML)
    assert len(plan.chunks) > 1
    assert all(c.token_count == tok.count(c.content) <= 64 for c in plan.chunks)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("huggingface/BAAI/bge-m3", ("BAAI/bge-m3", None)),
        ("huggingface/BAAI/bge-m3@5617a9f6", ("BAAI/bge-m3", "5617a9f6")),
    ],
)
def test_names_are_parsed(name: str, expected: tuple[str, str | None]) -> None:
    assert parse_hf_name(name) == expected


@pytest.mark.parametrize(
    "name", ["huggingface/bge-m3", "huggingface/../etc/x", "huggingface/a/b@x/y", "tiktoken/x"]
)
def test_malformed_names_are_refused(name: str) -> None:
    with pytest.raises(TokenizerUnavailable):
        parse_hf_name(name)


def test_the_bundled_tokenizer_needs_no_loading() -> None:
    assert load_tokenizer(TOKENIZER_NAME) is get_tokenizer()
    with pytest.raises(TokenizerUnavailable):
        load_tokenizer("sentencepiece/whatever")


def test_hugging_face_tokenizers_are_fetched_once_and_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tokenizer.json"
    tiny().save(str(path))
    calls: list[dict[str, Any]] = []

    def hf_hub_download(**kwargs: Any) -> str:
        calls.append(kwargs)
        return str(path)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", hf_hub_download)
    first = load_tokenizer("huggingface/BAAI/bge-m3@abc123", cache_dir="/models", allow_download=False)
    second = load_tokenizer("huggingface/BAAI/bge-m3@abc123")
    assert first is second and first.name == "huggingface/BAAI/bge-m3@abc123"
    assert calls == [
        {
            "repo_id": "BAAI/bge-m3",
            "filename": "tokenizer.json",  # only the tokenizer, never the weights
            "revision": "abc123",
            "cache_dir": "/models",
            "local_files_only": True,
        }
    ]
    assert first.count("the coach") == 2


@pytest.mark.parametrize("allow_download", [True, False])
def test_unavailable_tokenizers_fail_with_a_retry_hint(
    monkeypatch: pytest.MonkeyPatch, allow_download: bool
) -> None:
    def hf_hub_download(**kwargs: Any) -> str:
        raise OSError("offline")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", hf_hub_download)
    with pytest.raises(TokenizerUnavailable) as error:
        load_tokenizer("huggingface/BAAI/bge-m3", allow_download=allow_download)
    assert error.value.retryable is allow_download  # a missing offline cache will not fix itself
    assert "huggingface/BAAI/bge-m3" not in tokenizer_module._LOADED
