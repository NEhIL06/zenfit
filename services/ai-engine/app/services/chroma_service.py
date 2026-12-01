"""ChromaDB Vector Store & Hybrid Retrieval Engine (Dense + BM25 with RRF).

Supports both ChromaDB `/api/v1` (e.g., `chromadb/chroma:0.5.0`) and `/api/v2`
(Chroma 1.x / Cloud tenant+database paths), with explicit error logging and
in-memory fallback restricted to test/development modes.
"""

import math
import time
from typing import Any, Dict, List, Optional
import httpx

from app.config import settings
from app.core.logger import logger
from app.services.embedding_service import cosine_distance, embedding_service
from app.services.parent_child_service import parent_child_resolver


def _build_chroma_origin() -> str:
    if settings.CHROMA_SERVER_URL:
        return settings.CHROMA_SERVER_URL.rstrip("/")
    return f"http://{settings.CHROMA_HOST}:{settings.CHROMA_PORT}"


class ChromaService:
    """ChromaDB Hybrid Vector & Sparse Retrieval Service."""

    def __init__(self):
        self.origin = _build_chroma_origin()
        self.auth_token = settings.CHROMA_AUTH_TOKEN
        self.tenant = settings.CHROMA_TENANT
        self.database = settings.CHROMA_DATABASE
        self._api_version: Optional[str] = None
        self._memory_embeddings_hydrated = False

        # Seed chunks strictly for unit tests / offline dev fallback (embeddings computed lazily)
        self._memory_collections: Dict[str, List[Dict[str, Any]]] = {
            settings.CHROMA_GLOBAL_COLLECTION: [
                {
                    "id": "child_squat_01",
                    "parent_id": "parent_squat_kinetics",
                    "content": "Barbell back squat setup and kinetic execution: break simultaneously at hips and knees with neutral spine and intra-abdominal bracing.",
                    "metadata": {"source": "NSCA Essentials", "category": "biomechanics", "parent_id": "parent_squat_kinetics"},
                    "embed_seed": "Barbell back squat setup kinetic hips knees neutral spine bracing",
                },
                {
                    "id": "child_squat_02",
                    "parent_id": "parent_squat_kinetics",
                    "content": "Patellofemoral crepitus and knee pinch at bottom of squat: address restricted ankle dorsiflexion, cue external foot rotation, or use squat heel wedges to unload knee joint.",
                    "metadata": {"source": "NSCA Essentials", "category": "biomechanics", "parent_id": "parent_squat_kinetics"},
                    "embed_seed": "patellofemoral crepitus knee pinch bottom squat ankle dorsiflexion heel wedges",
                },
                {
                    "id": "child_serratus_01",
                    "parent_id": "parent_serratus_winging",
                    "content": "Scapular winging and serratus anterior activation: protocol involves supine protraction punches, forearm push-up plus, and wall slide shrugs with resistance band.",
                    "metadata": {"source": "JOSPT Clinical Guidelines", "category": "corrective_exercise", "parent_id": "parent_serratus_winging"},
                    "embed_seed": "scapular winging serratus anterior activation supine protraction push up plus wall slides",
                },
                {
                    "id": "child_hypertrophy_01",
                    "parent_id": "parent_hypertrophy_principles",
                    "content": "Muscular hypertrophy programming: 10 to 20 weekly working sets per muscle group at RPE 7-9 (1-3 repetitions in reserve) with progressive overload.",
                    "metadata": {"source": "Schoenfeld Hypertrophy", "category": "hypertrophy", "parent_id": "parent_hypertrophy_principles"},
                    "embed_seed": "muscular hypertrophy 10 to 20 weekly working sets RPE 7 to 9 progressive overload repetitions",
                },
                {
                    "id": "child_nutrition_01",
                    "parent_id": "parent_clinical_nutrition",
                    "content": "Sports nutrition targets: 1.6 to 2.2g/kg protein intake, with 300-500 kcal deficit for fat loss or 250-400 kcal surplus for lean mass gain.",
                    "metadata": {"source": "ISSN Nutrition Position", "category": "nutrition", "parent_id": "parent_clinical_nutrition"},
                    "embed_seed": "protein intake 1.6 to 2.2 g/kg caloric deficit fat loss caloric surplus lean mass gain",
                },
            ]
        }

    @property
    def base_url(self) -> str:
        return f"{self.origin}/api/v1"

    def _collections_url(self, api_version: str) -> str:
        if api_version == "v2":
            return f"{self.origin}/api/v2/tenants/{self.tenant}/databases/{self.database}/collections"
        return f"{self.origin}/api/v1/collections"

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        return headers

    def _ensure_memory_embeddings(self) -> None:
        if self._memory_embeddings_hydrated:
            return
        for items in self._memory_collections.values():
            for item in items:
                if "embedding" not in item:
                    seed = item.get("embed_seed") or item["content"]
                    item["embedding"] = embedding_service.embed_text(seed)
        self._memory_embeddings_hydrated = True

    async def _detect_api_version(self, client: httpx.AsyncClient) -> str:
        if self._api_version:
            return self._api_version

        for ver in ("v1", "v2"):
            res = await client.get(f"{self.origin}/api/{ver}/heartbeat", headers=self._headers())
            if res.status_code == 200:
                self._api_version = ver
                return ver
            if res.status_code not in (404, 410):
                res.raise_for_status()

        raise RuntimeError(f"ChromaDB server at {self.origin} did not respond 200 to v1 or v2 heartbeat")

    async def ping(self) -> bool:
        """Checks if ChromaDB server is online (v1 or v2)."""
        try:
            async with httpx.AsyncClient(timeout=1.5) as client:
                await self._detect_api_version(client)
                return True
        except Exception:
            return False

    async def _get_collection_id(
        self,
        client: httpx.AsyncClient,
        api_version: str,
        collection_name: str,
    ) -> Optional[str]:
        res = await client.get(
            f"{self._collections_url(api_version)}/{collection_name}",
            headers=self._headers(),
        )
        if res.status_code == 404:
            return None
        res.raise_for_status()
        return res.json()["id"]

    async def add_documents(
        self,
        docs: List[str],
        collection_name: str,
        metadatas: Optional[List[Dict[str, Any]]] = None,
    ) -> List[str]:
        """Adds text documents and embeddings into ChromaDB collection."""
        if not docs:
            return []

        ids = [f"{collection_name}_{int(time.time() * 1000)}_{i}" for i in range(len(docs))]
        metas = metadatas or [{} for _ in docs]
        embeddings = embedding_service.embed_batch(docs)

        if settings.ENVIRONMENT != "test":
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    api_ver = await self._detect_api_version(client)
                    col_url = self._collections_url(api_ver)
                    col_res = await client.post(
                        col_url,
                        json={"name": collection_name, "get_or_create": True},
                        headers=self._headers(),
                    )
                    col_res.raise_for_status()
                    col_id = col_res.json()["id"]

                    add_res = await client.post(
                        f"{col_url}/{col_id}/add",
                        json={
                            "ids": ids,
                            "documents": docs,
                            "embeddings": embeddings,
                            "metadatas": metas,
                        },
                        headers=self._headers(),
                    )
                    if add_res.status_code not in (200, 201, 204):
                        add_res.raise_for_status()

                    logger.info(
                        f"[ChromaService] Ingested {len(docs)} documents into collection '{collection_name}' (API {api_ver})"
                    )
                    return ids
            except Exception as err:
                if settings.is_production:
                    logger.error(f"[ChromaService] Production ingestion failed for '{collection_name}': {err}")
                    raise RuntimeError(f"ChromaDB ingestion failed: {err}") from err
                logger.warning(f"[ChromaService] ChromaDB server unavailable ({err}). Using in-memory dev fallback.")

        if collection_name not in self._memory_collections:
            self._memory_collections[collection_name] = []

        for doc, meta, doc_id, emb in zip(docs, metas, ids, embeddings):
            self._memory_collections[collection_name].append({
                "id": doc_id,
                "content": doc,
                "metadata": meta,
                "embedding": emb,
            })
        logger.info(f"[ChromaService] Added {len(docs)} docs to in-memory collection '{collection_name}'")
        return ids

    async def dense_search(self, query: str, collection_name: str, k: int = 15) -> List[Dict[str, Any]]:
        """Dense Vector Search against ChromaDB REST API (with dev/test fallback)."""
        query_vec = embedding_service.embed_text(query)

        if settings.ENVIRONMENT != "test":
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    api_ver = await self._detect_api_version(client)
                    col_id = await self._get_collection_id(client, api_ver, collection_name)
                    if not col_id:
                        return []

                    query_res = await client.post(
                        f"{self._collections_url(api_ver)}/{col_id}/query",
                        json={"query_embeddings": [query_vec], "n_results": k},
                        headers=self._headers(),
                    )
                    query_res.raise_for_status()
                    data = query_res.json()
                    docs = (data.get("documents") or [[]])[0]
                    metas = (data.get("metadatas") or [[]])[0]
                    distances = (data.get("distances") or [[]])[0]
                    ids = (data.get("ids") or [[]])[0]

                    results = []
                    for did, d, m, dist in zip(ids, docs, metas, distances):
                        results.append({
                            "id": did,
                            "content": d,
                            "text": d,
                            "metadata": m or {},
                            "score": 1.0 - (dist if dist is not None else 0.5),
                        })
                    return results
            except Exception as err:
                if settings.is_production:
                    logger.error(f"[ChromaService] Production dense search failed for '{collection_name}': {err}")
                    return []
                logger.warning(f"[ChromaService] REST dense search failed ({err}). Using in-memory dev fallback.")

        self._ensure_memory_embeddings()
        items = self._memory_collections.get(collection_name, [])
        scored = []
        for item in items:
            d = cosine_distance(query_vec, item["embedding"])
            scored.append({
                "id": item.get("id"),
                "content": item["content"],
                "text": item["content"],
                "metadata": item.get("metadata", {}),
                "score": 1.0 - d,
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:k]

    async def _fetch_collection_items_for_bm25(self, collection_name: str) -> List[Dict[str, Any]]:
        if settings.ENVIRONMENT != "test":
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    api_ver = await self._detect_api_version(client)
                    col_id = await self._get_collection_id(client, api_ver, collection_name)
                    if not col_id:
                        return []

                    res = await client.post(
                        f"{self._collections_url(api_ver)}/{col_id}/get",
                        json={"include": ["documents", "metadatas"], "limit": 200},
                        headers=self._headers(),
                    )
                    res.raise_for_status()
                    data = res.json()
                    ids = data.get("ids") or []
                    docs = data.get("documents") or []
                    metas = data.get("metadatas") or [{} for _ in docs]
                    return [
                        {"id": did, "content": doc, "metadata": meta or {}}
                        for did, doc, meta in zip(ids, docs, metas)
                        if doc
                    ]
            except Exception as err:
                if settings.is_production:
                    logger.error(f"[ChromaService] Production BM25 fetch failed for '{collection_name}': {err}")
                    return []
                logger.warning(f"[ChromaService] BM25 REST fetch failed ({err}). Using in-memory dev fallback.")

        return self._memory_collections.get(collection_name, [])

    async def sparse_bm25_search(self, query: str, collection_name: str, k: int = 15) -> List[Dict[str, Any]]:
        """Sparse BM25-style keyword search over Chroma collection documents."""
        items = await self._fetch_collection_items_for_bm25(collection_name)
        if not items:
            return []

        query_tokens = [w.lower() for w in query.split() if len(w) > 2]
        if not query_tokens:
            return []

        scored = []
        for item in items:
            content_lower = item["content"].lower()
            match_score = 0.0
            for qt in query_tokens:
                if qt in content_lower:
                    count = content_lower.count(qt)
                    match_score += math.log(1.0 + count) * 1.5

            if match_score > 0:
                scored.append({
                    "id": item.get("id"),
                    "content": item["content"],
                    "text": item["content"],
                    "metadata": item.get("metadata", {}),
                    "score": match_score,
                })

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:k]

    async def hybrid_search(self, query: str, user_id: Optional[str] = None, top_k: int = 15) -> List[Dict[str, Any]]:
        """Parallel Hybrid Search: Dense + Sparse BM25 fused via Reciprocal Rank Fusion (RRF, k=60)."""
        target_collections = [settings.CHROMA_GLOBAL_COLLECTION]
        if user_id:
            user_col = f"fitness_user_{user_id}"
            if settings.ENVIRONMENT != "test" or user_col in self._memory_collections:
                target_collections.append(user_col)

        dense_results: List[Dict[str, Any]] = []
        sparse_results: List[Dict[str, Any]] = []

        for col in target_collections:
            d_res = await self.dense_search(query, col, k=top_k)
            s_res = await self.sparse_bm25_search(query, col, k=top_k)
            dense_results.extend(d_res)
            sparse_results.extend(s_res)

        rrf_scores: Dict[str, float] = {}
        doc_map: Dict[str, Dict[str, Any]] = {}

        for rank, doc in enumerate(dense_results):
            doc_id = doc.get("id") or str(hash(doc["content"]))
            doc_map[doc_id] = doc
            rrf_scores[doc_id] = rrf_scores.get(doc_id, 0.0) + (1.0 / (60.0 + (rank + 1)))

        for rank, doc in enumerate(sparse_results):
            doc_id = doc.get("id") or str(hash(doc["content"]))
            doc_map[doc_id] = doc
            rrf_scores[doc_id] = rrf_scores.get(doc_id, 0.0) + (1.0 / (60.0 + (rank + 1)))

        sorted_doc_ids = sorted(rrf_scores.keys(), key=lambda did: rrf_scores[did], reverse=True)
        fused_candidates = [doc_map[did] for did in sorted_doc_ids[:top_k]]

        hydrated_parents = parent_child_resolver.resolve_and_deduplicate(fused_candidates)
        return hydrated_parents[:top_k]

    async def search_for_user(self, query: str, user_id: Optional[str] = None, k: int = 4) -> List[Dict[str, Any]]:
        """Backward-compatible search wrapper."""
        return await self.hybrid_search(query, user_id=user_id, top_k=k)


chroma_service = ChromaService()
