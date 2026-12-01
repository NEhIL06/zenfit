"""Comprehensive Unit & Integration Tests for Next-Gen Agentic Self-RAG Pipeline.
Verifies all 6 Upgradation Pillars:
1. Redis VSS Semantic Retrieval Caching & Passage-ID pointer bypass.
2. Phase 1 Upfront Query Translation Router (direct, rag_fusion, decomposition, step_back).
3. Hybrid Retrieval & Parent-Child chunk hydration deduplication.
4. FlashRank Multilingual Cross-Encoder Reranking & Confidence Gating (tau >= 0.65).
5. Phase 2 Adaptive Re-Retrieval Ladder & Plateau Detection Circuit Breaker.
6. Context-Aware Web Search Fallback & Agentic Tool Calling (generate_exercise_visual).
"""

from unittest.mock import MagicMock
import asyncio
import pytest
from app.config import settings
from app.services.embedding_service import embedding_service, EmbeddingService, cosine_distance
from app.services.redis_vss_service import redis_vss_service
from app.services.rerank_service import rerank_service
from app.services.query_translation_service import query_translation_service
from app.services.parent_child_service import parent_child_resolver
from app.services.adaptive_ladder import adaptive_ladder, AdaptiveRetrievalLadder
from app.services.web_search_service import web_search_service
from app.services.rag_service import rag_pipeline


# 1. Embedding & Redis VSS Semantic Cache Tests
def test_embedding_dimensions_and_normalization():
    vec = embedding_service.embed_text("barbell squat biomechanics")
    assert len(vec) == 768
    norm = sum(x * x for x in vec) ** 0.5
    assert abs(norm - 1.0) < 1e-4

    # Paraphrased / overlapping phrases must be significantly closer than unrelated phrases
    v_paraphrase = embedding_service.embed_text("barbell squats biomechanics and form")
    v_unrelated = embedding_service.embed_text("marathon carbohydrate hydration schedule")
    assert cosine_distance(vec, v_paraphrase) < cosine_distance(vec, v_unrelated)


def test_embedding_service_calls_gemini_embedding_001(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test_gemini_key")
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "gemini")

    svc = EmbeddingService(dim=768)
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {"embeddings": [{"values": [3.0, 4.0] + [0.0] * 766}]}
    mock_client = MagicMock()
    mock_client.post.return_value = mock_resp
    svc._http_client = mock_client

    vec = svc.embed_text("barbell back squat")
    assert len(vec) == 768
    assert abs(vec[0] - 0.6) < 1e-6
    assert abs(vec[1] - 0.8) < 1e-6
    call_kwargs = mock_client.post.call_args
    assert "gemini-embedding-001:batchEmbedContents" in call_kwargs.args[0]
    assert call_kwargs.kwargs["json"]["requests"][0]["outputDimensionality"] == 768


def test_redis_vss_semantic_cache_hit_and_miss():
    async def _test():
        cached_query = "How to perform barbell squat with good form"
        paraphrased_query = "How to do barbell squats with good form"
        doc_ids = ["parent_squat_kinetics"]

        # Before caching: should be MISS
        miss_res = await redis_vss_service.find_similar_passages(cached_query, threshold_distance=0.18)
        assert miss_res is None

        # Cache query vector -> doc IDs
        stored = await redis_vss_service.store_query_passages(cached_query, doc_ids, ttl=600)
        assert stored is True

        # Paraphrased query: should be Semantic Cache HIT (not just exact string match)
        hit_res = await redis_vss_service.find_similar_passages(paraphrased_query, threshold_distance=0.18)
        assert hit_res is not None
        assert hit_res == doc_ids

        # Unrelated query: should be Cache MISS
        unrelated_res = await redis_vss_service.find_similar_passages(
            "what is the best macro ratio for marathon running",
            threshold_distance=0.18,
        )
        assert unrelated_res is None

    asyncio.run(_test())


# 2. Phase 1 Upfront Query Translation Router Tests
def test_query_translation_routes():
    # A. Kinetic pain symptom -> step_back
    plan_pain = query_translation_service.translate_query("why do my knees pinch at bottom of squat")
    assert plan_pain.route == "step_back"
    assert len(plan_pain.search_queries) == 2
    assert any("patellofemoral" in q for q in plan_pain.search_queries)

    # B. Compound multi-intent -> decomposition
    plan_comp = query_translation_service.translate_query("give me a 4-day PPL split and what to eat to cut 5kg")
    assert plan_comp.route == "decomposition"
    assert len(plan_comp.search_queries) == 2

    # C. Vernacular / Slang -> rag_fusion
    plan_slang = query_translation_service.translate_query("how to fix winged scapula")
    assert plan_slang.route == "rag_fusion"
    assert len(plan_slang.search_queries) == 3

    # D. Clean direct -> direct
    plan_direct = query_translation_service.translate_query("what is the recommended daily protein intake")
    assert plan_direct.route == "direct"
    assert len(plan_direct.search_queries) == 1


# 3. Parent-Child Chunk Hydration & Deduplication Tests
def test_parent_child_resolution_and_deduplication():
    child_chunks = [
        {"id": "c1", "parent_id": "parent_squat_kinetics", "content": "child needle 1"},
        {"id": "c2", "parent_id": "parent_squat_kinetics", "content": "child needle 2"},
        {"id": "c3", "parent_id": "parent_hypertrophy_principles", "content": "child needle 3"},
    ]
    resolved = parent_child_resolver.resolve_and_deduplicate(child_chunks)
    assert len(resolved) == 2
    parent_ids = {r["id"] for r in resolved}
    assert "parent_squat_kinetics" in parent_ids
    assert "parent_hypertrophy_principles" in parent_ids
    squat_doc = next(r for r in resolved if r["id"] == "parent_squat_kinetics")
    assert "barbell back squat" in squat_doc["content"].lower()


# 4. FlashRank Cross-Encoder & Confidence Gating Tests
def test_flashrank_reranker_and_confidence_filter():
    query = "serratus anterior activation exercises"
    passages = [
        {"id": "1", "content": "Serratus anterior activation punches and wall slides"},
        {"id": "2", "content": "Caloric deficit promotes fat loss in sedentary adults"},
    ]
    scored = rerank_service.rerank_all(query, passages)
    assert len(scored) == 2
    assert scored[0]["id"] == "1"
    assert scored[0]["score"] > scored[1]["score"]

    confident = rerank_service.rerank(query, passages)
    assert len(confident) >= 1
    assert confident[0]["id"] == "1"


# 5. Adaptive Re-Retrieval Ladder & Plateau Detection Tests
def test_adaptive_ladder_baseline_success():
    async def _test():
        candidates = [
            {"id": "p1", "content": "Barbell back squat kinetic chain and quad activation", "score": 0.85}
        ]
        docs, route = await adaptive_ladder.execute_ladder(
            original_query="barbell back squat",
            initial_candidates=candidates,
        )
        assert "round_0" in route
        assert len(docs) > 0

    asyncio.run(_test())


def test_adaptive_ladder_plateau_detection_to_web():
    async def _test():
        class PlateauMockChroma:
            async def hybrid_search(self, *args, **kwargs):
                return [{"id": "plateau_doc", "content": "no new information", "score": 0.45}]

        plateau_ladder = AdaptiveRetrievalLadder(
            chroma=PlateauMockChroma(),
            reranker=rerank_service,
            redis_vss=redis_vss_service,
            web=web_search_service,
        )
        candidates = [
            {"id": "weak_1", "content": "no new information", "score": 0.45}
        ]
        docs, route = await plateau_ladder.execute_ladder(
            original_query="obscure neurological deficit test",
            initial_candidates=candidates,
        )
        assert route == "web_search_fallback"
        assert len(docs) > 0
        assert any("Clinical Web Search" in d.get("metadata", {}).get("source", "") for d in docs)

    asyncio.run(_test())


# 6. Context-Aware Web Search Fallback Engine Tests
def test_web_search_fallback_synthesis():
    async def _test():
        query = "patellofemoral crepitus rehabilitation"
        docs = await web_search_service.synthesize_and_search(query)
        assert len(docs) > 0
        top = docs[0]
        assert "content" in top
        assert "source" in top["metadata"]

    asyncio.run(_test())


# 7. Agentic Tool-Calling Detection Tests
def test_detect_visual_tool_call():
    tool_call = rag_pipeline.detect_visual_tool_call("Can you demonstrate proper form for the Barbell Back Squat?")
    assert tool_call is not None
    assert tool_call.tool == "generate_exercise_visual"
    assert tool_call.args["category"] == "exercise"
    assert "Squat" in tool_call.args["item_name"]

    meal_call = rag_pipeline.detect_visual_tool_call("What does a balanced high-protein salmon meal look like?")
    assert meal_call is not None
    assert meal_call.tool == "generate_exercise_visual"
    assert meal_call.args["category"] == "meal"

    no_tool = rag_pipeline.detect_visual_tool_call("Good morning coach!")
    assert no_tool is None


# 8. End-to-End Chat API Pipeline Integration Tests
def test_chat_api_with_tool_call_and_vss(client):
    payload = {
        "message": "Please show me proper form and technique for the barbell squat",
        "userId": "usr_vss_test",
        "userPlanContext": "Goal: Hypertrophy, Active injury: Mild right knee crepitus",
    }
    response = client.post("/v1/chat", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert "response" in data
    assert data["classification"] == "fitness"
    assert len(data["sources"]) > 0
    assert data["tool_calls"] is not None
    assert len(data["tool_calls"]) > 0
    assert data["tool_calls"][0]["tool"] == "generate_exercise_visual"
    assert "retrieval_route" in data


def test_chat_sse_stream_tool_call_event(client):
    payload = {
        "message": "Demonstrate the setup and technique for barbell squat",
        "userId": "usr_sse_test",
    }
    response = client.post("/v1/chat", json=payload, headers={"Accept": "text/event-stream"})
    assert response.status_code == 200
    text = response.text
    assert "event: tool_call" in text
    assert "generate_exercise_visual" in text
    assert "data:" in text
    assert '"done": true' in text


def test_chroma_service_handles_201_add_and_v2_detection(monkeypatch):
    from app.services.chroma_service import ChromaService

    async def _test():
        monkeypatch.setattr(settings, "ENVIRONMENT", "development")
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "test_key")

        svc = ChromaService()
        svc.origin = "http://mock-chroma:8000"

        class FakeResp:
            def __init__(self, status_code, payload=None):
                self.status_code = status_code
                self._payload = payload or {}

            def json(self):
                return self._payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(f"HTTP {self.status_code}")

        calls = []

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get(self, url, headers=None):
                calls.append(("GET", url))
                if url.endswith("/api/v1/heartbeat"):
                    return FakeResp(410)
                if url.endswith("/api/v2/heartbeat"):
                    return FakeResp(200)
                if url.endswith("/collections/col_test"):
                    return FakeResp(200, {"id": "col_uuid_1"})
                return FakeResp(404)

            async def post(self, url, json=None, headers=None):
                calls.append(("POST", url))
                if url.endswith("/collections"):
                    return FakeResp(200, {"id": "col_uuid_1"})
                if url.endswith("/col_uuid_1/add"):
                    return FakeResp(201, True)
                if url.endswith("/col_uuid_1/query"):
                    return FakeResp(200, {
                        "ids": [["doc_1"]],
                        "documents": [["Barbell squat cue"]],
                        "metadatas": [[{"source": "ChromaTest"}]],
                        "distances": [[0.12]],
                    })
                return FakeResp(404)

        import app.services.chroma_service as cs_mod
        monkeypatch.setattr(cs_mod.httpx, "AsyncClient", FakeAsyncClient)
        monkeypatch.setattr(cs_mod.embedding_service, "embed_batch", lambda docs: [[0.1] * 768 for _ in docs])
        monkeypatch.setattr(cs_mod.embedding_service, "embed_text", lambda q: [0.1] * 768)

        ids = await svc.add_documents(["Barbell squat cue"], collection_name="col_test")
        assert len(ids) == 1
        assert svc._api_version == "v2"
        assert any("/api/v2/tenants/" in u and u.endswith("/add") for _, u in calls)

        res = await svc.dense_search("squat", collection_name="col_test")
        assert len(res) == 1
        assert res[0]["content"] == "Barbell squat cue"

    asyncio.run(_test())


def test_chroma_service_production_does_not_silently_fallback(monkeypatch):
    from app.services.chroma_service import ChromaService

    async def _test():
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "NODE_ENV", "production")

        svc = ChromaService()
        svc.origin = "http://unreachable-chroma:9999"

        import app.services.chroma_service as cs_mod
        monkeypatch.setattr(cs_mod.embedding_service, "embed_batch", lambda docs: [[0.1] * 768 for _ in docs])
        monkeypatch.setattr(cs_mod.embedding_service, "embed_text", lambda q: [0.1] * 768)

        with pytest.raises(RuntimeError, match="ChromaDB ingestion failed"):
            await svc.add_documents(["test doc"], collection_name="col_prod")

        results = await svc.dense_search("squat", collection_name="fitness_global_knowledge")
        assert results == []

    asyncio.run(_test())
