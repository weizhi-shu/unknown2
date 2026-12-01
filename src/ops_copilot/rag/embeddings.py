import re
from collections import Counter
from collections.abc import Sequence
from hashlib import blake2b
from math import hypot, log1p
from typing import Protocol

from openai import OpenAI

from ops_copilot.config import Settings

_MIXED_WORDS = re.compile(
    r"(?P<han>[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]+)"
    r"|(?P<identifier>[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*)"
)


class EmbeddingProvider(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def tokenize_mixed(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _MIXED_WORDS.finditer(text):
        han = match.group("han")
        if han:
            tokens.extend(han)
            tokens.extend(han[index : index + 2] for index in range(len(han) - 1))
        else:
            tokens.append(match.group().lower())
    return tokens


class LocalHashEmbeddingProvider:
    def __init__(self, dim: int = 256) -> None:
        if dim <= 0:
            raise ValueError("向量维度必须大于 0")
        self.dim = dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            vector = [0.0] * self.dim
            for token, count in Counter(tokenize_mixed(text)).items():
                digest = blake2b(token.encode("utf-8"), digest_size=8).digest()
                bucket = int.from_bytes(digest[:7], "little") % self.dim
                sign = 1 if digest[7] & 1 else -1
                weight = 0.5 if not token.isascii() and len(token) == 1 else 1.0
                vector[bucket] += sign * weight * log1p(count)
            norm = hypot(*vector)
            vectors.append([value / norm for value in vector] if norm else vector)
        return vectors


class OpenAIEmbeddingProvider:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = "",
        api_key: str = "",
        client: OpenAI | None = None,
    ) -> None:
        if not model.strip():
            raise ValueError("openai Embedding 模式需要 EMBEDDING_MODEL")
        if client is None:
            if not api_key:
                raise ValueError("openai Embedding 模式需要 EMBEDDING_API_KEY")
            client = OpenAI(
                base_url=base_url or "https://api.openai.com/v1", api_key=api_key
            )
        self._client = client
        self._model = model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        vectors = []
        batch_size = 128
        for start in range(0, len(texts), batch_size):
            batch = list(texts[start : start + batch_size])
            result = self._client.embeddings.create(
                model=self._model, input=batch, encoding_format="float"
            )
            data = sorted(result.data, key=lambda item: item.index)
            if [item.index for item in data] != list(range(len(batch))):
                raise ValueError("Embedding 端点返回的向量编号与输入不一致")
            vectors.extend(item.embedding for item in data)
        return vectors


def create_embedding_provider(settings: Settings) -> EmbeddingProvider:
    if settings.embedding_mode == "openai":
        return OpenAIEmbeddingProvider(
            model=settings.embedding_model,
            base_url=settings.embedding_base_url,
            api_key=settings.embedding_api_key.get_secret_value(),
        )
    return LocalHashEmbeddingProvider()
