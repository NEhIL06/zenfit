"""Dense Vector Embedding Service for ZenFit AI Engine.

Provides L2-normalized 768-dimensional embeddings using:
1. Gemini Embedding API (`gemini-embedding-001` with `outputDimensionality=768`), or
2. Local CPU ONNX (`fastembed` with `BAAI/bge-base-en-v1.5`) when configured/installed.

In `ENVIRONMENT == "test"`, uses a deterministic word/character-ngram feature projection
so offline unit tests can exercise cosine similarity without external API calls.
Non-test environments fail explicitly instead of silently hashing strings to noise.
"""

from collections import OrderedDict
import hashlib
import math
import re
import struct
from typing import Dict, List, Optional
import httpx

from app.config import settings
from app.core.logger import logger

try:
    from fastembed import TextEmbedding
except ImportError:
    TextEmbedding = None


def l2_normalize(vec: List[float]) -> List[float]:
    """L2-normalizes a vector to unit length."""
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return [0.0 for _ in vec]
    return [x / norm for x in vec]


_TEST_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from",
    "how", "i", "in", "is", "it", "of", "on", "or", "perform", "should",
    "the", "to", "what", "with",
}


def _lexical_projection_for_tests(text: str, dim: int = 768) -> List[float]:
    """Offline deterministic n-gram feature projection strictly for ENVIRONMENT == 'test'.

    Unlike whole-string hashing, token + character 3-gram hashing preserves lexical overlap
    between closely phrased queries in offline unit tests.
    """
    clean = re.sub(r"[^a-z0-9\s]", " ", text.strip().lower())
    raw_tokens = [t for t in clean.split() if len(t) > 1 and t not in _TEST_STOPWORDS]
    tokens = [t[:-1] if len(t) > 4 and t.endswith("s") else t for t in raw_tokens]
    if not tokens:
        tokens = [text.strip().lower() or "empty"]

    vec = [0.0] * dim
    features: List[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 2.0))
        if len(tok) >= 3:
            for idx in range(len(tok) - 2):
                features.append((f"c:{tok[idx:idx + 3]}", 1.0))

    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    return l2_normalize(vec)


def pack_vector_to_bytes(vector: List[float]) -> bytes:
    """Packs float array into little-endian 32-bit IEEE 754 binary buffer for Redis VSS."""
    return struct.pack(f"{len(vector)}f", *vector)


def unpack_bytes_to_vector(blob: bytes) -> List[float]:
    """Unpacks binary buffer into float array."""
    count = len(blob) // 4
    return list(struct.unpack(f"{count}f", blob))


def cosine_distance(v1: List[float], v2: List[float]) -> float:
    """Returns Cosine Distance D = 1.0 - Cosine Similarity."""
    dot = sum(a * b for a, b in zip(v1, v2))
    sim = max(-1.0, min(1.0, dot))
    return 1.0 - sim


class EmbeddingService:
    """Provides 768-dim L2-normalized embeddings for ChromaDB and Redis VSS."""

    def __init__(self, dim: int = 768, cache_size: int = 512):
        self.dim = dim
        self._cache_size = cache_size
        self._cache: OrderedDict[str, List[float]] = OrderedDict()
        self._fastembed_model: Optional[object] = None
        self._http_client: Optional[httpx.Client] = None

    def _get_http_client(self) -> httpx.Client:
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = httpx.Client(timeout=10.0)
        return self._http_client

    def _get_fastembed_model(self):
        if self._fastembed_model is None and TextEmbedding is not None:
            self._fastembed_model = TextEmbedding(
                model_name=settings.FASTEMBED_MODEL,
                cache_dir=settings.FLASHRANK_CACHE_DIR,
            )
            logger.info(f"[EmbeddingService] Loaded local ONNX model '{settings.FASTEMBED_MODEL}'")
        return self._fastembed_model

    def _cache_get(self, key: str) -> Optional[List[float]]:
        vec = self._cache.get(key)
        if vec is not None:
            self._cache.move_to_end(key)
        return vec

    def _cache_set(self, key: str, vec: List[float]) -> None:
        self._cache[key] = vec
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

    def _embed_via_gemini(self, texts: List[str]) -> List[List[float]]:
        """Calls Gemini `gemini-embedding-001` batchEmbedContents with outputDimensionality."""
        if not settings.GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not configured for Gemini embeddings")

        model_path = f"models/{settings.GEMINI_EMBEDDING_MODEL}"
        url = f"https://generativelanguage.googleapis.com/v1beta/{model_path}:batchEmbedContents"
        payload = {
            "requests": [
                {
                    "model": model_path,
                    "content": {"parts": [{"text": t}]},
                    "outputDimensionality": self.dim,
                }
                for t in texts
            ]
        }

        response = self._get_http_client().post(
            url,
            headers={"x-goog-api-key": settings.GEMINI_API_KEY},
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        embeddings = data.get("embeddings") or []
        if len(embeddings) != len(texts):
            raise RuntimeError(
                f"Gemini embedding count mismatch: expected {len(texts)}, got {len(embeddings)}"
            )
        return [l2_normalize(item["values"]) for item in embeddings]

    def _embed_via_fastembed(self, texts: List[str]) -> List[List[float]]:
        model = self._get_fastembed_model()
        if model is None:
            raise RuntimeError("fastembed is not installed")
        vectors = list(model.embed(texts))
        return [l2_normalize([float(x) for x in v]) for v in vectors]

    def _resolve_provider(self) -> str:
        if settings.ENVIRONMENT == "test":
            return "test_projection"

        pref = (settings.EMBEDDING_PROVIDER or "auto").lower()
        if pref == "test_projection":
            if settings.is_production:
                raise RuntimeError("test_projection embeddings are forbidden in production")
            return "test_projection"
        if pref == "gemini":
            return "gemini"
        if pref == "fastembed":
            return "fastembed"

        if settings.GEMINI_API_KEY:
            return "gemini"
        if TextEmbedding is not None:
            return "fastembed"
        raise RuntimeError(
            "No real embedding provider configured. Set GEMINI_API_KEY or install fastembed."
        )

    def embed_text(self, text: str) -> List[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []

        provider = self._resolve_provider()
        if provider == "test_projection":
            return [_lexical_projection_for_tests(t, dim=self.dim) for t in texts]

        results: Dict[int, List[float]] = {}
        missing_indices: List[int] = []
        missing_texts: List[str] = []

        for idx, text in enumerate(texts):
            cache_key = f"{provider}:{self.dim}:{text.strip()}"
            cached = self._cache_get(cache_key)
            if cached is not None:
                results[idx] = cached
            else:
                missing_indices.append(idx)
                missing_texts.append(text)

        if missing_texts:
            if provider == "gemini":
                try:
                    computed = self._embed_via_gemini(missing_texts)
                except Exception as err:
                    if TextEmbedding is not None:
                        logger.warning(f"[EmbeddingService] Gemini embed failed ({err}); falling back to fastembed.")
                        computed = self._embed_via_fastembed(missing_texts)
                    else:
                        raise RuntimeError(f"Gemini embedding request failed: {err}") from err
            else:
                computed = self._embed_via_fastembed(missing_texts)

            for idx, text, vec in zip(missing_indices, missing_texts, computed):
                cache_key = f"{provider}:{self.dim}:{text.strip()}"
                self._cache_set(cache_key, vec)
                results[idx] = vec

        return [results[i] for i in range(len(texts))]


embedding_service = EmbeddingService(dim=settings.REDIS_VSS_DIM)
