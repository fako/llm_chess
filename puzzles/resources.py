"""
The Datagrowth resource that generates puzzles, on top of the Anthropic vendor that ships with Datagrowth.
"""
from typing import ClassVar

from datagrowth.registry import DATAGROWTH_REGISTRY, Tag
from datagrowth.resources.http.extractors.requests import RequestsExtractor
import datagrowth.resources.storage.file_system  # noqa: F401 registers the file_system storage
from datagrowth.vendors.anthropic.resources import AnthropicPromptResource


# Thinking counts towards the output tokens and at roughly 95 tokens per second a generation of 96k output tokens
# (MAX_TOKENS in puzzles.generation) takes about 17 minutes. That is far beyond the timeout of the extractor that
# Datagrowth uses for LLMs.
puzzles_extractor = Tag(category="extractor", value="requests_puzzles")
DATAGROWTH_REGISTRY.register_extractor(puzzles_extractor, RequestsExtractor, config={"timeout": 1800})


class PuzzlePromptResource(AnthropicPromptResource):
    EXTRACTOR: ClassVar[Tag | None] = puzzles_extractor
    # Keeps every generation on disk, so a puzzle can be traced back to the response it came from
    STORAGE: ClassVar[Tag | None] = Tag(category="storage", value="file_system")
