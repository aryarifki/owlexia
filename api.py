"""FastAPI Backend Server for Indonesian Legal AI Agent."""
import hmac
import os
from typing import Dict, Any, Optional, List
from pathlib import Path
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from engine.agent_system import LegalAgentOrchestrator
from engine.database import OwlexiaDatabase
from crawler_connector.connector import CrawlerConnector
from crawler_connector.pipeline import LegalDataPipeline
from seed_regulations import get_all_articles

app = FastAPI(
    title="OWLEXIA API - Indonesian Legal AI Intelligence",
    description="Sistem Intelijen & Penalaran Hukum Proaktif Indonesia berbasis Peraturan.go.id, KUHP WvS, UU 1/2023, KUHAP, dan Yurisprudensi MK",
    version="1.0.0"
)

from fastapi.middleware.gzip import GZipMiddleware

app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from engine.prompt_manager import PromptManager

orchestrator = LegalAgentOrchestrator()
connector = CrawlerConnector()
pipeline = LegalDataPipeline()
db = OwlexiaDatabase()
prompt_manager = PromptManager()


class QueryRequest(BaseModel):
    query: str
    case_context: Optional[Dict[str, Any]] = None
    force_assessment: bool = False


class IngestRequest(BaseModel):
    detail_url: str


class UpdatePromptRequest(BaseModel):
    prompt_content: str


@app.get("/api/prompt")
def get_system_prompt():
    return {
        "metadata": prompt_manager.get_metadata(),
        "prompt_content": prompt_manager.get_system_prompt()
    }


@app.post("/api/prompt")
def update_system_prompt(req: UpdatePromptRequest):
    if not req.prompt_content.strip():
        raise HTTPException(status_code=400, detail="Prompt content cannot be empty")
    success = prompt_manager.update_system_prompt(req.prompt_content)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to save prompt file")
    return {
        "success": True,
        "message": "System prompt updated and hot-reloaded successfully",
        "metadata": prompt_manager.get_metadata()
    }


@app.get("/api/health")
def health():
    db_ok = db.test_connection()
    return {
        "status": "online",
        "service": "OWLEXIA - Indonesian Legal AI Intelligence",
        "version": "1.0.0",
        "database": "connected" if db_ok else "offline",
        "db_articles_count": db.get_total_articles_count() if db_ok else 0
    }


@app.get("/api/crawler-status")
def get_crawler_status():
    stats = connector.get_crawler_stats()
    stats["db_connected"] = db.test_connection()
    stats["db_regulations"] = db.get_regulations_list()
    return stats


@app.post("/api/sync-database")
def sync_database():
    """Reloads articles from PostgreSQL database into AI retriever memory."""
    count = orchestrator.reload_articles_from_db()
    return {
        "success": True,
        "total_articles_in_memory": count,
        "message": f"Berhasil menyinkronkan {count} pasal dari PostgreSQL ke dalam memori agen AI"
    }


@app.get("/api/regulations")
def list_regulations(limit: int = 500, offset: int = 0):
    articles = orchestrator.retriever.articles
    slice_articles = articles[offset : offset + limit] if limit > 0 else articles
    return {
        "total_articles": len(articles),
        "articles": [
            {
                "id": a.id,
                "regulation": a.regulation_name,
                "number": a.regulation_number,
                "article": a.article_number,
                "status": a.status.value,
                "chapter": a.chapter
            }
            for a in slice_articles
        ]
    }


@app.post("/api/query")
def process_legal_query(req: QueryRequest):
    if not req.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    try:
        resp = orchestrator.process_query(
            user_query=req.query,
            case_context=req.case_context,
            force_assessment=req.force_assessment
        )

        citations = [
            {
                "regulation": a.regulation_name,
                "regulation_number": a.regulation_number,
                "regulation_year": a.regulation_year,
                "article_number": a.article_number,
                "content": a.content,
                "explanation": a.explanation,
                "source_url": a.source_url,
                "document_url": a.document_url,
                "similarity": a.similarity,
            }
            for a in resp.retrieved_articles
        ]
        reasoning_mode = resp.assessment.reasoning_mode if resp.assessment else None
        token_usage = resp.assessment.token_usage if resp.assessment else None
        return {
            "is_clarification_mode": resp.is_clarification_mode,
            "message": resp.message,
            "completeness_score": resp.completeness.score,
            "missing_elements": resp.completeness.missing_critical_elements,
            "clarification_questions": [q.model_dump() for q in resp.questions],
            "assessment": resp.assessment.model_dump() if resp.assessment else None,
            "retrieved_articles": [a.model_dump() for a in resp.retrieved_articles],
            "citations": citations,
            "retrieval_method": "hybrid_bm25_fts_pgvector_hnsw",
            "reasoning_mode": reasoning_mode,
            "token_usage": token_usage,
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Terjadi kesalahan pemrosesan analisis hukum: {str(e)}")


@app.get("/api/semantic-search")
def semantic_search(q: str, limit: int = 5):
    """Query vektor langsung ke pgvector HNSW (all-MiniLM-L6-v2 ONNX)."""
    if not q.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")
    from engine.embedder import embed_query, MODEL_NAME

    qvec = embed_query(q)
    rows = db.search_articles_semantic(qvec, limit=limit)
    articles = []
    for r in rows:
        meta = db._parse_metadata(r.get("regulation_metadata"))
        articles.append({
            "regulation": r.get("regulation_name"),
            "regulation_number": str(r.get("nomor")),
            "regulation_year": int(r.get("tahun") or 0),
            "slug": r.get("peraturan_id_slug"),
            "article_number": str(r.get("article_number")),
            "content": r.get("content"),
            "similarity": float(r.get("similarity") or 0.0),
            "source_url": r.get("sumber_url"),
            "document_url": meta.get("drive_url"),
        })
    decisions = []
    for r in db.search_court_decisions_semantic(qvec, limit=min(limit, 3)):
        meta = db._parse_metadata(r.get("metadata"))
        decisions.append({
            "nomor_putusan": r.get("nomor_putusan"),
            "lembaga": r.get("lembaga_peradilan"),
            "tahun": r.get("tahun"),
            "amar_putusan": r.get("amar_putusan"),
            "kaidah_hukum": r.get("kaidah_hukum"),
            "similarity": float(r.get("similarity") or 0.0),
            "source_url": r.get("sumber_url"),
            "document_url": r.get("pdf_path") or meta.get("drive_url"),
        })
    return {
        "query": q,
        "retrieval_method": "pgvector_hnsw_cosine",
        "embedding_model": MODEL_NAME,
        "articles": articles,
        "court_decisions": decisions,
    }


def require_ingest_token(
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token")
) -> None:
    """Lindungi endpoint ingest: fail-closed bila token admin belum diset."""
    expected = os.getenv("OWLEXIA_INGEST_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            status_code=403,
            detail="Endpoint ingest dinonaktifkan: OWLEXIA_INGEST_TOKEN belum dikonfigurasi",
        )
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=401, detail="Kredensial admin tidak valid")


@app.post("/api/ingest")
def ingest_regulation(req: IngestRequest, _: None = Depends(require_ingest_token)):
    if not req.detail_url.strip():
        raise HTTPException(status_code=400, detail="URL cannot be empty")
    try:
        articles = pipeline.ingest_from_detail_url(req.detail_url)
        if not articles:
            raise HTTPException(status_code=422, detail="Failed to scrape or extract articles from URL")
        orchestrator.retriever.add_articles(articles)
        return {
            "success": True,
            "regulation_name": articles[0].regulation_name,
            "regulation_number": articles[0].regulation_number,
            "articles_extracted": len(articles)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Sajikan aset statis di path /static (sesuai referensi index.html) dan root HTML.
# Sebelumnya mount "/" membuat /static/style.css dicari di static/static/style.css -> 404.
web_dist = Path(__file__).resolve().parent / "web" / "dist"
static_dir = Path(__file__).resolve().parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

if web_dist.exists():
    assets_dir = web_dist / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")
    INDEX_HTML = web_dist / "index.html"
else:
    INDEX_HTML = static_dir / "index.html"


@app.get("/", include_in_schema=False)
def serve_index():
    return FileResponse(INDEX_HTML)
