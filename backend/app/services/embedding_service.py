import logging
import time

from app.config import settings


logger = logging.getLogger(__name__)


class EmbeddingService:
    QUERY_INSTRUCTION = (
        "Represent this sentence for searching relevant passages: "
    )

    GEMINI_BATCH_SIZE = 32
    GEMINI_MAX_RETRIES = 5
    # Free-tier quotas reset on a per-minute token window, so a short
    # exponential backoff just burns retries.
    GEMINI_RATE_LIMIT_WAIT = 61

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
                    if attempt == self.GEMINI_MAX_RETRIES - 1:
                        raise

                    if self._is_rate_limited(exc):
                        delay = self.GEMINI_RATE_LIMIT_WAIT
                    else:
                        delay = min(60, 2 ** attempt * 2)
                    logger.warning(
                        "Gemini embedding failed (%s); retrying in %ss",
                        exc,
                        delay,
                    )
                    time.sleep(delay)

            vectors.extend(
                self._normalize(embedding.values)
                for embedding in result.embeddings
            )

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