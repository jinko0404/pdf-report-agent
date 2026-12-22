from functools import lru_cache
from math import isfinite

MODEL_ID = "intfloat/multilingual-e5-small"
MODEL_REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
DIMENSION = 384
EMBEDDING_VERSION = f"{MODEL_ID}@{MODEL_REVISION}"


class EmbeddingUnavailable(Exception):
    pass


@lru_cache(maxsize=1)
def _model():
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(MODEL_ID, revision=MODEL_REVISION, device="cpu", local_files_only=True)


def embed(texts: list[str], *, query: bool = False) -> list[list[float]]:
    if not texts:
        return []
    prefix = "query: " if query else "passage: "
    try:
        vectors = _model().encode([prefix + t for t in texts], batch_size=16,
                                  normalize_embeddings=True, show_progress_bar=False).tolist()
    except Exception as exc:
        raise EmbeddingUnavailable("Local embedding model is unavailable") from exc
    if len(vectors) != len(texts) or any(
        len(vector) != DIMENSION or not all(map(isfinite, vector)) or not any(vector)
        for vector in vectors
    ):
        raise EmbeddingUnavailable("Unexpected embedding output")
    return vectors
