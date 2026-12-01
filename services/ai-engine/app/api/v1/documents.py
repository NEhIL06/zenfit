"""Document Ingestion API Router (POST /v1/documents).
Ingests fitness and nutrition guidelines into ChromaDB for vector retrieval.
"""

from typing import Optional
from fastapi import APIRouter, Depends
from app.config import settings
from app.core.security import get_optional_user_id, get_current_user_role
from app.core.errors import ForbiddenError, UnauthorizedError
from app.schemas.documents import DocumentIngestRequest, DocumentIngestResponse
from app.services.chroma_service import chroma_service

router = APIRouter(prefix="/documents", tags=["Knowledge Ingestion"])


@router.post(
    "",
    response_model=DocumentIngestResponse,
    summary="Ingest Documents into ChromaDB Vector Store",
)
async def ingest_documents(
    request: DocumentIngestRequest,
    user_id: Optional[str] = Depends(get_optional_user_id),
    user_role: Optional[str] = Depends(get_current_user_role),
) -> DocumentIngestResponse:
    """Ingests texts into either the global collection or a specific user's collection."""
    # Resolve target user and prevent IDOR
    if user_id:
        if request.userId and request.userId != user_id:
            raise ForbiddenError("Cannot ingest documents for another user ID")
        effective_user_id = user_id
    elif request.userId and not settings.is_production:
        effective_user_id = request.userId
    else:
        effective_user_id = None

    # Check permission for global knowledge ingestion
    if request.collection_name == settings.CHROMA_GLOBAL_COLLECTION:
        if user_role != "admin" and settings.is_production:
            raise ForbiddenError("Admin privileges required to ingest into the global knowledge collection")
        col_name = settings.CHROMA_GLOBAL_COLLECTION
    elif request.collection_name:
        if settings.is_production and user_role != "admin":
            expected_collection = f"fitness_user_{effective_user_id}" if effective_user_id else None
            if request.collection_name != expected_collection:
                raise ForbiddenError("Cannot ingest documents into another user's collection")
        col_name = request.collection_name
    elif effective_user_id:
        col_name = f"fitness_user_{effective_user_id}"
    else:
        if settings.is_production:
            raise UnauthorizedError("Authentication required for document ingestion")
        col_name = settings.CHROMA_GLOBAL_COLLECTION

    doc_texts = [d.content for d in request.documents]
    metas = [d.metadata or {} for d in request.documents]

    ids = await chroma_service.add_documents(doc_texts, collection_name=col_name, metadatas=metas)

    return DocumentIngestResponse(
        status="success",
        ingested_chunks=len(ids),
        collection=col_name,
    )
