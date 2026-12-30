from __future__ import annotations

import os
import sys
import time
import json
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

from dotenv import load_dotenv
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Setup paths
BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
DOCS_DIR = PROJECT_ROOT / "data" / "documents"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Load environment variables
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv()

# Logger
logging.basicConfig(level=logging.INFO)
LOGGER = logging.getLogger("campusos.ai")

# Import helpdesk agent internals
from helpdesk_agent.agent import HelpdeskGraph
from helpdesk_agent.guardrails import GuardrailViolation
from helpdesk_agent.retrieval import VectorStore
from helpdesk_agent.config import get_settings

# Initialize FastAPI App
app = FastAPI(
    title="CampusOS AI Helpdesk",
    description="Enterprise Campus Intelligence & Virtual Assistant Platform",
    version="2.4.0"
)

# Enable CORS (restricted via ALLOWED_ORIGINS env var)
_allowed_origins = [
    o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()
]
if _allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

# Mount Static Files and Templates
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Per-college singleton caches ("global" key used for public visitors without a college_id)
_graph_instances: Dict[str, HelpdeskGraph] = {}
_vector_store_instances: Dict[str, VectorStore] = {}


def _college_scope(college_id: Optional[int]) -> tuple[str, str, Path]:
    settings = get_settings()
    if college_id is not None and int(college_id) > 0:
        cid = int(college_id)
        docs_dir = DOCS_DIR / f"college_{cid}"
        docs_dir.mkdir(parents=True, exist_ok=True)
        return str(cid), f"college_{cid}_knowledge", docs_dir
    return "global", settings.chroma_collection, DOCS_DIR


def _resolve_user_from_request(request: Optional[Request]) -> Optional[dict]:
    """Read and verify the signed campusos_token JWT payload when available."""
    if request is None:
        return None
    token = request.cookies.get("campusos_token")
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        from auth import decode_access_token
        payload = decode_access_token(token)
        if isinstance(payload, dict):
            return payload
    except Exception:
        pass
    return None


def _resolve_college_id_from_request(request: Optional[Request]) -> Optional[int]:
    """Read college_id from signed campusos_token JWT cookie when available."""
    payload = _resolve_user_from_request(request)
    if payload and payload.get("college_id") is not None:
        try:
            return int(payload["college_id"])
        except (TypeError, ValueError):
            return None
    return None


def get_vector_store(college_id: Optional[int] = None) -> VectorStore:
    scope_key, collection_name, docs_dir = _college_scope(college_id)
    if scope_key not in _vector_store_instances:
        _vector_store_instances[scope_key] = VectorStore(
            collection_name=collection_name,
            documents_dir=docs_dir,
        )
    return _vector_store_instances[scope_key]


def get_graph(college_id: Optional[int] = None) -> HelpdeskGraph:
    scope_key, _, _ = _college_scope(college_id)
    if scope_key not in _graph_instances:
        LOGGER.info("Initializing CampusOS LangGraph Engine for scope=%s...", scope_key)
        _graph_instances[scope_key] = HelpdeskGraph(
            vector_store=get_vector_store(college_id)
        )
    return _graph_instances[scope_key]


def rebuild_knowledge_base(college_id: Optional[int] = None) -> int:
    """Rebuild ChromaDB for a specific college (or global scope) and refresh live references."""
    scope_key, _, _ = _college_scope(college_id)
    vs = get_vector_store(college_id)
    chunk_count = vs.rebuild_from_documents()
    graph = _graph_instances.get(scope_key)
    if graph is not None and hasattr(graph, "vector_store"):
        graph.vector_store = vs
    return chunk_count


# ---------------------------------------------------------------------------
# Request/Response Models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    question: str
    session_id: Optional[str] = "default"


class ChatResponse(BaseModel):
    answer: str
    sources: List[str] = []
    session_id: str
    latency_ms: float
    status: str
    error: Optional[str] = None
    timestamp: str


# ---------------------------------------------------------------------------
# Core Web Application Route
# ---------------------------------------------------------------------------

@app.get("/agent/campus", response_class=HTMLResponse)
@app.get("/agent/campus/", response_class=HTMLResponse)
@app.get("/agent/helpdesk", response_class=HTMLResponse)
@app.get("/agent/helpdesk/", response_class=HTMLResponse)
@app.get("/", response_class=HTMLResponse)
async def serve_app(request: Request):
    """Renders the single SaaS application interface."""
    auth_user = _resolve_user_from_request(request)
    auth_role = (auth_user.get("role") or "").strip().lower() if auth_user else ""
    is_authenticated = bool(auth_user and auth_role in {"student", "teacher", "hod"})
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "version": int(time.time()),
            "is_authenticated": is_authenticated,
            "auth_role": auth_role if is_authenticated else "",
        }
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# ---------------------------------------------------------------------------
# Chat API Endpoint
# ---------------------------------------------------------------------------

@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(request: Request, payload: ChatRequest):
    """Processes user queries through LangGraph RAG scoped to the user's college."""
    start_time = time.time()
    session_id = (payload.session_id or "default").strip()
    question = payload.question.strip()

    if not question:
        raise HTTPException(status_code=400, detail="Question cannot be empty.")

    college_id = _resolve_college_id_from_request(request)
    if college_id is not None:
        session_id = f"college_{college_id}:{session_id}"

    try:
        graph = get_graph(college_id=college_id)
        result = graph.invoke(question=question, session_id=session_id)
        
        answer = result.get("answer", "I could not locate specific details in the college knowledge base.")
        
        # Clean unique source references
        raw_sources = result.get("sources", [])
        clean_sources = []
        for s in raw_sources:
            # Clean path to basename
            s_clean = s.replace(str(DOCS_DIR) + "/", "").replace(str(PROJECT_ROOT) + "/", "")
            if s_clean not in clean_sources:
                clean_sources.append(s_clean)

        latency_ms = round((time.time() - start_time) * 1000, 2)

        return ChatResponse(
            answer=answer,
            sources=clean_sources,
            session_id=session_id,
            latency_ms=latency_ms,
            status="success",
            timestamp=datetime.now().isoformat()
        )

    except GuardrailViolation as exc:
        latency_ms = round((time.time() - start_time) * 1000, 2)
        LOGGER.warning("Guardrail blocked request: %s", exc)
        return ChatResponse(
            answer=str(exc),
            sources=[],
            session_id=session_id,
            latency_ms=latency_ms,
            status="guardrail_blocked",
            error=str(exc),
            timestamp=datetime.now().isoformat()
        )

    except Exception as exc:
        LOGGER.exception("Error processing chat: %s", exc)
        latency_ms = round((time.time() - start_time) * 1000, 2)
        return ChatResponse(
            answer="I encountered an unexpected issue while processing your question. Please rephrase or try again in a moment.",
            sources=[],
            session_id=session_id,
            latency_ms=latency_ms,
            status="error",
            error=str(exc),
            timestamp=datetime.now().isoformat()
        )


# ---------------------------------------------------------------------------
# Info & Health
# ---------------------------------------------------------------------------

@app.get("/api/info")
async def get_info(request: Request):
    """Returns platform metadata and status."""
    college_id = _resolve_college_id_from_request(request)
    vs = get_vector_store(college_id=college_id)
    return {
        "name": "CampusOS AI Helpdesk",
        "version": "2.4.0",
        "model": "Qwen 3.6 27B (Groq Enterprise) • Gemini 2.5 Backup",
        "collection": vs.collection_name,
        "indexed_chunks": vs.count(),
        "status": "operational"
    }


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    reload_enabled = os.getenv("RELOAD", "false").strip().lower() in {"1", "true", "yes"}
    uvicorn.run("web.app:app", host="0.0.0.0", port=port, reload=reload_enabled)
