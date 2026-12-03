"""Build an isolated, resumable local BGE index from a read-only MySQL snapshot."""
import os
import sys
from pathlib import Path

os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
os.environ['ANONYMIZED_TELEMETRY'] = 'False'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.chdir(Path(__file__).resolve().parents[1])

from sqlalchemy import text
from app.database import engine
from app.services.chunking_service import chunk_article
import chromadb
from sentence_transformers import SentenceTransformer
import hashlib
import json
import time

MODEL = 'BAAI/bge-base-en-v1.5'
NAME = 'newsense_research_bge_v1'
PATH = Path('research_chroma_data')

def main():
    with engine.connect() as conn:
        conn.execute(text('START TRANSACTION READ ONLY'))
        articles = [dict(r) for r in conn.execute(text('SELECT id,title,source,source_url,category,published_at,content FROM articles ORDER BY id')).mappings()]
        conn.rollback()
    chunks = []
    for a in articles:
        for i, doc in enumerate(chunk_article(a['content'] or '')):
            metadata = {k: str(a[k] or '') for k in ('title','source','source_url','category')}
            metadata.update(article_id=str(a['id']), chunk_index=i, published_at=a['published_at'].isoformat() if a['published_at'] else '')
            chunks.append((f"{a['id']}_chunk_{i}", doc, metadata))
    expected = {x[0] for x in chunks}
    fingerprint = hashlib.sha256()
    for chunk in chunks:
        fingerprint.update(json.dumps(chunk, sort_keys=True, ensure_ascii=False).encode('utf-8'))
    digest = fingerprint.hexdigest()
    print(f'Snapshot: {len(articles)} articles, {len(chunks)} chunks, fingerprint {digest}', flush=True)
    assert len({x[2]['article_id'] for x in chunks}) == len(articles), 'Some articles have no usable chunks'
    model = SentenceTransformer(MODEL, local_files_only=True)
    client = chromadb.PersistentClient(path=str(PATH))
    col = client.get_or_create_collection(NAME, embedding_function=None, metadata={'hnsw:space':'cosine','model':MODEL,'snapshot_sha256':digest})
    if col.metadata.get('snapshot_sha256') != digest:
        raise RuntimeError('Existing research collection belongs to a different snapshot; refusing to overwrite')
    existing = set(col.get(include=[])['ids'])
    if not existing <= expected:
        raise RuntimeError('Unexpected existing chunk IDs; refusing to overwrite')
    pending = [x for x in chunks if x[0] not in existing]
    print(f'Already indexed: {len(existing)}; pending: {len(pending)}', flush=True)
    start = time.monotonic()
    for offset in range(0, len(pending), 32):
        batch = pending[offset:offset+32]
        vectors = model.encode([x[1] for x in batch], batch_size=8, normalize_embeddings=True, show_progress_bar=False)
        col.upsert(ids=[x[0] for x in batch], documents=[x[1] for x in batch], metadatas=[x[2] for x in batch], embeddings=vectors.tolist())
        done = offset + len(batch)
        print(f'Indexed {len(existing)+done}/{len(chunks)} chunks; elapsed {time.monotonic()-start:.1f}s', flush=True)
    result = col.get(include=['metadatas'])
    assert set(result['ids']) == expected
    indexed_articles = {m['article_id'] for m in result['metadatas']}
    dated = {str(a['id']) for a in articles if a['published_at']}
    assert indexed_articles == {str(a['id']) for a in articles}
    assert dated <= indexed_articles
    q = model.encode(['Represent this sentence for searching relevant passages: Mysuru Dasara inauguration'], normalize_embeddings=True).tolist()
    hits = col.query(query_embeddings=q, n_results=3, include=['metadatas','distances'])
    print('VERIFIED', json.dumps({'articles':len(indexed_articles),'dated_articles':len(dated),'chunks':col.count(),'dimension':model.get_sentence_embedding_dimension(),'sample_titles':[m['title'] for m in hits['metadatas'][0]]}), flush=True)

if __name__ == '__main__':
    main()
