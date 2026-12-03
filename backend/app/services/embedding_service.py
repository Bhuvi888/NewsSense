import logging
import re
import time

from app.config import settings


logger = logging.getLogger(__name__)


class EmbeddingQuotaExhausted(RuntimeError):
    """The provider's daily quota is spent; retrying only wastes more quota."""


class EmbeddingService:
    QUERY_INSTRUCTION = (
        "Represent this sentence for searching relevant passages: "
    )

    GEMINI_BATCH_SIZE = 32
    GEMINI_MAX_RETRIES = 4
    # A 429 asking us to wait this long means the per-day cap is gone. Every
    # failed attempt still counts as a request, so retrying would just eat
    # tomorrow's budget — abort and let the caller rerun later instead.
    GEMINI_DAILY_WAIT_THRESHOLD = 15 * 60
    # Free tier caps ~30k tokens/minute plus 100 requests/minute. Pausing
    # between batches keeps us under both, so we never trip a 429 at all.
    GEMINI_BATCH_PAUSE = 45
    # Fallback when a 429 carries no retryDelay hint.
    GEMINI_RATE_LIMIT_WAIT = 30

    def __init__(self, model_name: str, provider: str = "local"):
        self.model_name = model_name
        self.provider = provider.strip().lower()
        self.model = None
        self._gemini_client = None

    def _get_model(self):
        if self.model is None:
            from sentence_transformers import SentenceTransformer

            print(f"Loading embedding model: {self.model_name}")
            self.model = SentenceTransformer(self.model_name)

        return self.model

    def _get_gemini_client(self):
        if self._gemini_client is None:
            if not settings.gemini_api_key:
                raise RuntimeError(
                    "GEMINI_API_KEY is required when EMBEDDING_PROVIDER=gemini."
                )

            from google import genai

            self._gemini_client = genai.Client(
                api_key=settings.gemini_api_key
            )

        return self._gemini_client

    @staticmethod
    def _normalize(vector: list[float]) -> list[float]:
        norm = sum(value * value for value in vector) ** 0.5

        if not norm:
            return list(vector)

        return [value / norm for value in vector]

    @staticmethod
    def _is_rate_limited(exc: Exception) -> bool:
        text = str(exc)
        return (
            getattr(exc, "code", None) == 429
            or "429" in text
            or "RESOURCE_EXHAUSTED" in text.upper()
        )

    @staticmethod
    def _retry_delay_seconds(exc: Exception) -> float | None:
        """Extract the provider's retryDelay hint (e.g. '42.7s', '62505s')."""
        match = re.search(
            r"retryDelay['\"]?\s*:\s*['\"]?([0-9.]+)s",
            str(exc),
        )
        return float(match.group(1)) if match else None

    def _gemini_embed(
        self,
        texts: list[str],
        task_type: str,
    ) -> list[list[float]]:
        from google.genai import types

        client = self._get_gemini_client()
        config = types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=settings.embedding_dimensions,
        )
        vectors: list[list[float]] = []

        for start in range(0, len(texts), self.GEMINI_BATCH_SIZE):
            batch = texts[start : start + self.GEMINI_BATCH_SIZE]

            for attempt in range(self.GEMINI_MAX_RETRIES):
                try:
                    result = client.models.embed_content(
                        model=settings.gemini_embedding_model,
                        contents=batch,
                        config=config,
                    )
                    break
                except Exception as exc:
                    delay = self._retry_delay_seconds(exc)

                    if (
                        self._is_rate_limited(exc)
                        and delay is not None
                        and delay >= self.GEMINI_DAILY_WAIT_THRESHOLD
                    ):
                        raise EmbeddingQuotaExhausted(
                            "Gemini embedding daily quota exhausted; it resets"
                            f" in about {delay / 3600:.1f}h. Progress is saved —"
                            " rerun the backfill (without --reset) afterwards."
                        ) from exc

                    if attempt == self.GEMINI_MAX_RETRIES - 1:
                        raise

                    if self._is_rate_limited(exc):
                        # Wait out the exact window the provider reports.
                        wait = (
                            delay + 2
                            if delay is not None
                            else self.GEMINI_RATE_LIMIT_WAIT
                        )
                    else:
                        wait = min(60, 2 ** attempt * 2)
                    logger.warning(
                        "Gemini embedding failed (%s); retrying in %.0fs",
                        exc,
                        wait,
                    )
                    time.sleep(wait)

            vectors.extend(
                self._normalize(embedding.values)
                for embedding in result.embeddings
            )

            if start + self.GEMINI_BATCH_SIZE < len(texts):
                time.sleep(self.GEMINI_BATCH_PAUSE)

        return vectors

    def embed_document(self, text: str) -> list[float]:
        """
        Embed an article/document.

        BGE recommends no retrieval instruction for documents.
        """
        return self.embed_documents([text])[0]

    def embed_query(self, query: str) -> list[float]:
        """
        Embed a user's search query.

        BGE recommends a retrieval instruction for
        short query -> long passage retrieval.
        """
        if self.provider == "gemini":
            return self._gemini_embed(
                [query],
                task_type="RETRIEVAL_QUERY",
            )[0]

        model = self._get_model()

        query_with_instruction = (
            self.QUERY_INSTRUCTION + query
        )

        return model.encode(
            query_with_instruction,
            normalize_embeddings=True,
        ).tolist()

    def embed_documents(
        self,
        texts: list[str],
    ) -> list[list[float]]:
        if not texts:
            return []

        if self.provider == "gemini":
            return self._gemini_embed(
                texts,
                task_type="RETRIEVAL_DOCUMENT",
            )

        model = self._get_model()

        return model.encode(
            texts,
            normalize_embeddings=True,
            show_progress_bar=False,
        ).tolist()


embedding_service = EmbeddingService(
    settings.embedding_model_name,
    provider=settings.embedding_provider,
)