import logging
import uuid

from app.config import settings
from app.services.chunking_service import chunk_article
from app.services.embedding_service import (
    EmbeddingQuotaExhausted,
    embedding_service,
)


logger = logging.getLogger(__name__)


def _point_id(article_id, chunk_index: int) -> str:
    return str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"{article_id}_chunk_{chunk_index}")
    )


class ChromaVectorStore:
    def __init__(self, collection_name: str, embedding_service):
        import chromadb

        self.embedding_service = embedding_service
        self.collection_name = collection_name
        if settings.chroma_host:
            client_kwargs = {
                "host": settings.chroma_host,
                "port": settings.chroma_port,
                "ssl": settings.chroma_ssl,
            }
            if settings.chroma_token:
                client_kwargs["headers"] = {
                    "Authorization": f"Bearer {settings.chroma_token}"
                }
            self.client = chromadb.HttpClient(**client_kwargs)
        else:
            self.client = chromadb.PersistentClient(
                path=settings.chroma_persist_directory
            )
        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def _build_chunks(self, article) -> list[str]:
        return chunk_article(article.content) if article.content else []

    def index_article(self, article) -> int:
        chunks = self._build_chunks(article)
        if not chunks:
            raise ValueError(f"Article {article.id} has no content to index.")

        embeddings = self.embedding_service.embed_documents(chunks)
        published_str = (
            article.published_at.isoformat() if article.published_at else ""
        )
        ids = [f"{article.id}_chunk_{i}" for i in range(len(chunks))]
        metadatas = [
            {
                "article_id": article.id,
                "chunk_index": i,
                "title": article.title or "",
                "source": article.source or "",
                "source_url": article.source_url or "",
                "category": article.category or "",
                "published_at": published_str,
            }
            for i in range(len(chunks))
        ]
        self.collection.upsert(
            ids=ids,
            embeddings=embeddings,
            documents=chunks,
            metadatas=metadatas,
        )
        return len(chunks)

    def search(
        self,
        query: str,
        top_k: int = 10,
        max_distance: float | None = None,
    ) -> list[dict]:
        collection_count = self.collection.count()
        if collection_count == 0:
            return []

        query_embedding = self.embedding_service.embed_query(query)
        results = self.collection.query(
            query_embeddings=[query_embedding],
            n_results=min(top_k, collection_count),
            include=["documents", "metadatas", "distances"],
        )

        ids = results.get("ids", [[]])[0]
        documents = results.get("documents", [[]])[0]
        metadatas = results.get("metadatas", [[]])[0]
        distances = results.get("distances", [[]])[0]
        items = []
        for i, item_id in enumerate(ids):
            metadata = metadatas[i] if i < len(metadatas) else {}
            distance = distances[i] if i < len(distances) else None
            if max_distance is not None and distance is not None and distance > max_distance:
                continue
            items.append(
                {
                    "chunk_id": item_id,
                    "article_id": metadata.get("article_id"),
                    "chunk_index": metadata.get("chunk_index"),
                    "document": documents[i] if i < len(documents) else "",
                    "distance": distance,
                    "metadata": metadata,
                }
            )
        return items

    def reset_collection(self) -> None:
        try:
            self.client.delete_collection(self.collection_name)
        except Exception:
            pass
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )


class _CollectionCount:
    def __init__(self, store: "AzureSearchVectorStore"):
        self.store = store

    def count(self) -> int:
        return self.store.count()


class AzureSearchVectorStore:
    def __init__(self, index_name: str, embedding_service):
        if not settings.azure_search_endpoint or not settings.azure_search_api_key:
            raise RuntimeError(
                "AZURE_SEARCH_ENDPOINT and AZURE_SEARCH_API_KEY are required "
                "when VECTOR_STORE_BACKEND=azure_search."
            )

        from azure.core.credentials import AzureKeyCredential
        from azure.search.documents import SearchClient
        from azure.search.documents.indexes import SearchIndexClient
        from azure.search.documents.indexes.models import (
            HnswAlgorithmConfiguration,
            HnswParameters,
            SearchField,
            SearchFieldDataType,
            SearchIndex,
            SimpleField,
            VectorSearch,
            VectorSearchProfile,
        )

        self.embedding_service = embedding_service
        self.collection_name = index_name
        credential = AzureKeyCredential(settings.azure_search_api_key)
        self._index_client = SearchIndexClient(
            endpoint=settings.azure_search_endpoint,
            credential=credential,
        )
        self._ensure_index(
            SearchIndex,
            SearchField,
            SearchFieldDataType,
            SimpleField,
            VectorSearch,
            VectorSearchProfile,
            HnswAlgorithmConfiguration,
            HnswParameters,
        )
        self._client = SearchClient(
            endpoint=settings.azure_search_endpoint,
            index_name=index_name,
            credential=credential,
        )
        self.collection = _CollectionCount(self)

    def _ensure_index(
        self,
        SearchIndex,
        SearchField,
        SearchFieldDataType,
        SimpleField,
        VectorSearch,
        VectorSearchProfile,
        HnswAlgorithmConfiguration,
        HnswParameters,
    ) -> None:
        fields = [
            SimpleField(name="id", type=SearchFieldDataType.String, key=True),
            SearchField(
                name="content",
                type=SearchFieldDataType.String,
                searchable=True,
            ),
            SearchField(
                name="embedding",
                type=SearchFieldDataType.Collection(SearchFieldDataType.Single),
                searchable=True,
                vector_search_dimensions=settings.azure_search_vector_dimensions,
                vector_search_profile_name="cosine-profile",
            ),
            SimpleField(name="article_id", type=SearchFieldDataType.String, filterable=True),
            SimpleField(name="chunk_index", type=SearchFieldDataType.Int32, filterable=True),
            SearchField(name="title", type=SearchFieldDataType.String, searchable=True),
            SearchField(name="source", type=SearchFieldDataType.String, searchable=True, filterable=True),
            SimpleField(name="source_url", type=SearchFieldDataType.String),
            SearchField(name="category", type=SearchFieldDataType.String, searchable=True, filterable=True),
            SimpleField(name="published_at", type=SearchFieldDataType.String, filterable=True),
        ]
        vector_search = VectorSearch(
            algorithms=[
                HnswAlgorithmConfiguration(
                    name="cosine-hnsw",
                    parameters=HnswParameters(metric="cosine"),
                )
            ],
            profiles=[
                VectorSearchProfile(
                    name="cosine-profile",
                    algorithm_configuration_name="cosine-hnsw",
                )
            ],
        )
        self._index_client.create_or_update_index(
            SearchIndex(
                name=self.collection_name,
                fields=fields,
                vector_search=vector_search,
            )
        )

    def _build_chunks(self, article) -> list[str]:
        return chunk_article(article.content) if article.content else []

    def index_article(self, article) -> int:
        chunks = self._build_chunks(article)
        if not chunks:
            raise ValueError(f"Article {article.id} has no content to index.")

        embeddings = self.embedding_service.embed_documents(chunks)
        published_str = (
            article.published_at.isoformat() if article.published_at else ""
        )
        documents = [
            {
                "id": f"{article.id}_chunk_{i}",
                "content": chunk,
                "embedding": embeddings[i],
                "article_id": str(article.id),
                "chunk_index": i,
                "title": article.title or "",
                "source": article.source or "",
                "source_url": article.source_url or "",
                "category": article.category or "",
                "published_at": published_str,
            }
            for i, chunk in enumerate(chunks)
        ]
        for start in range(0, len(documents), 500):
            self._client.upload_documents(documents[start : start + 500])
        return len(documents)

    def count(self) -> int:
        return self._client.get_document_count()

    def search(
        self,
        query: str,
        top_k: int = 10,
        max_distance: float | None = None,
    ) -> list[dict]:
        count = self.count()
        if count == 0:
            return []

        from azure.search.documents.models import VectorizedQuery

        results = self._client.search(
            search_text=None,
            vector_queries=[
                VectorizedQuery(
                    vector=self.embedding_service.embed_query(query),
                    k_nearest_neighbors=top_k,
                    fields="embedding",
                )
            ],
            top=top_k,
            select=[
                "id",
                "content",
                "article_id",
                "chunk_index",
                "title",
                "source",
                "source_url",
                "category",
                "published_at",
            ],
        )

        items = []
        for result in results:
            score = float(result.get("@search.score", 0.0))
            distance = 1.0 - score
            if max_distance is not None and distance > max_distance:
                continue
            metadata = {
                "article_id": result.get("article_id"),
                "chunk_index": result.get("chunk_index"),
                "title": result.get("title", ""),
                "source": result.get("source", ""),
                "source_url": result.get("source_url", ""),
                "category": result.get("category", ""),
                "published_at": result.get("published_at", ""),
            }
            items.append(
                {
                    "chunk_id": result.get("id"),
                    "article_id": result.get("article_id"),
                    "chunk_index": result.get("chunk_index"),
                    "document": result.get("content", ""),
                    "distance": distance,
                    "metadata": metadata,
                }
            )
        return items

    def reset_collection(self) -> None:
        ids = [
            doc["id"]
            for doc in self._client.search(search_text="*", select=["id"])
        ]
        for start in range(0, len(ids), 500):
            self._client.delete_documents(
                documents=[{"id": item_id} for item_id in ids[start : start + 500]]
            )


class _QdrantCollectionCount:
    def __init__(self, store: "QdrantVectorStore"):
        self.store = store

    def count(self) -> int:
        return self.store.count()


class QdrantVectorStore:
    def __init__(self, collection_name: str, embedding_service):
        if not settings.qdrant_url:
            raise RuntimeError(
                "QDRANT_URL is required when VECTOR_STORE_BACKEND=qdrant."
            )

        from qdrant_client import QdrantClient

        self.embedding_service = embedding_service
        self.collection_name = collection_name
        self.client = QdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key or None,
            timeout=30,
        )
        self.collection = _QdrantCollectionCount(self)

    def _ensure_collection(self, dimensions: int) -> None:
        from qdrant_client import models

        if not self.client.collection_exists(self.collection_name):
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=models.VectorParams(
                    size=dimensions,
                    distance=models.Distance.COSINE,
                ),
            )

    def _build_chunks(self, article) -> list[str]:
        return chunk_article(article.content) if article.content else []

    def _build_point(
        self,
        article,
        chunk_index: int,
        chunk: str,
        embedding: list[float],
    ):
        from qdrant_client import models

        published_str = (
            article.published_at.isoformat() if article.published_at else ""
        )
        return models.PointStruct(
            id=_point_id(article.id, chunk_index),
            vector=embedding,
            payload={
                "document": chunk,
                "article_id": str(article.id),
                "chunk_index": chunk_index,
                "title": article.title or "",
                "source": article.source or "",
                "source_url": article.source_url or "",
                "category": article.category or "",
                "published_at": published_str,
            },
        )

    def index_article(self, article) -> int:
        chunks = self._build_chunks(article)
        if not chunks:
            raise ValueError(f"Article {article.id} has no content to index.")

        embeddings = self.embedding_service.embed_documents(chunks)
        self._ensure_collection(len(embeddings[0]))
        points = [
            self._build_point(article, index, chunk, embeddings[index])
            for index, chunk in enumerate(chunks)
        ]
        self.client.upsert(collection_name=self.collection_name, points=points)
        return len(points)

    def existing_point_ids(self) -> set[str]:
        if not self.client.collection_exists(self.collection_name):
            return set()

        ids: set[str] = set()
        offset = None
        while True:
            points, offset = self.client.scroll(
                collection_name=self.collection_name,
                limit=1000,
                offset=offset,
                with_payload=False,
                with_vectors=False,
            )
            ids.update(str(point.id) for point in points)
            if offset is None:
                break
        return ids

    def index_articles(
        self,
        articles,
        batch_size: int = 64,
        skip_ids: set[str] | None = None,
    ) -> dict:
        """Embed and upsert many articles while keeping embedding calls batched."""
        indexed = 0
        skipped = 0
        chunks_total = 0
        errors: list[str] = []
        pending: list[tuple] = []
        pending_chunks = 0

        def flush() -> None:
            nonlocal indexed, chunks_total
            if not pending:
                return

            rows = [
                (article, chunk_index, chunk)
                for article, chunks in pending
                for chunk_index, chunk in enumerate(chunks)
            ]
            try:
                vectors = self.embedding_service.embed_documents(
                    [chunk for _, _, chunk in rows]
                )
                self._ensure_collection(len(vectors[0]))
                points = [
                    self._build_point(article, chunk_index, chunk, vector)
                    for (article, chunk_index, chunk), vector in zip(
                        rows, vectors
                    )
                ]
                self.client.upsert(
                    collection_name=self.collection_name,
                    points=points,
                )
            except EmbeddingQuotaExhausted:
                raise
            except Exception as exc:
                # Fanning out into one call per article only makes a
                # throttled provider worse; leave it to the resumeable rerun.
                if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc).upper():
                    errors.append(
                        f"{len(pending)} articles: rate limited, rerun to fill"
                    )
                else:
                    # A failed batch is retried per article so one bad
                    # document does not lose the other 63.
                    for article, _chunks in pending:
                        try:
                            article_chunks = self.index_article(article)
                        except Exception as article_exc:
                            errors.append(f"{article.id}: {article_exc}")
                        else:
                            indexed += 1
                            chunks_total += article_chunks
            else:
                indexed += len(pending)
                chunks_total += len(rows)
            pending.clear()

        for article in articles:
            chunks = self._build_chunks(article)
            if not chunks:
                errors.append(f"{article.id}: no content to index")
                continue

            if skip_ids:
                point_ids = {
                    _point_id(article.id, index) for index in range(len(chunks))
                }
                if point_ids <= skip_ids:
                    skipped += 1
                    continue

            pending.append((article, chunks))
            pending_chunks += len(chunks)

            if pending_chunks >= batch_size:
                flush()
                pending_chunks = 0

        flush()

        return {
            "indexed": indexed,
            "skipped": skipped,
            "chunks": chunks_total,
            "errors": errors,
        }

    def count(self) -> int:
        if not self.client.collection_exists(self.collection_name):
            return 0
        return self.client.count(
            collection_name=self.collection_name, exact=True
        ).count

    def search(
        self,
        query: str,
        top_k: int = 10,
        max_distance: float | None = None,
    ) -> list[dict]:
        if not self.client.collection_exists(self.collection_name):
            return []

        results = self.client.query_points(
            collection_name=self.collection_name,
            query=self.embedding_service.embed_query(query),
            limit=top_k,
            with_payload=True,
        )

        items = []
        for point in results.points:
            distance = 1.0 - float(point.score)
            if max_distance is not None and distance > max_distance:
                continue
            payload = point.payload or {}
            items.append(
                {
                    "chunk_id": str(point.id),
                    "article_id": payload.get("article_id"),
                    "chunk_index": payload.get("chunk_index"),
                    "document": payload.get("document", ""),
                    "distance": distance,
                    "metadata": payload,
                }
            )
        return items

    def reset_collection(self) -> None:
        if self.client.collection_exists(self.collection_name):
            self.client.delete_collection(self.collection_name)


if settings.vector_store_backend.lower() == "azure_search":
    vector_store = AzureSearchVectorStore(
        index_name=settings.azure_search_index_name,
        embedding_service=embedding_service,
    )
elif settings.vector_store_backend.lower() == "qdrant":
    vector_store = QdrantVectorStore(
        collection_name=settings.qdrant_collection_name,
        embedding_service=embedding_service,
    )
else:
    vector_store = ChromaVectorStore(
        collection_name="newsense_articles_bge",
        embedding_service=embedding_service,
    )
