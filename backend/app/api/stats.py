import asyncio
import datetime
import os
import time
from pathlib import Path
from fastapi import APIRouter, Query
from typing import Dict, Any, List, Optional

from app.core.config import settings
from app.services.albert_client import albert_client
from app.services.watcher_service import watcher_service

try:
    from app.core.logger import get_recent_logs, get_user_usage_stats, get_session_metrics
except ImportError:
    def get_recent_logs():
        return []
    def get_user_usage_stats():
        return []
    def get_session_metrics():
        return {
            "vision_24b_calls": 0,
            "reranker_calls": 0,
            "albert_api_requests": 0,
            "errors_count": 0,
            "server_started_at": "-",
            "recent_logs_count": 0,
        }

router = APIRouter(prefix="/stats", tags=["stats"])

# Cache mémoire court (30s) pour éviter de re-interroger Albert API à chaque changement d'onglet
_STATS_CACHE: Dict[str, Any] = {
    "timestamp": 0.0,
    "remote_data": None,
}
_CACHE_TTL_SECONDS = 30.0


async def _fetch_albert_remote_stats() -> Dict[str, Any]:
    """
    Interroge Albert API en parallèle en isolant strictement les collections PRIVÉES :
    - Les collections publiques sont comptées à part mais n'entrent JAMAIS dans les KPI documents/chunks/formats.
    - Les documents sont récupérés uniquement pour vos collections privées (en parallèle).
    """
    if not settings.ALBERT_API_KEY:
        return {
            "api_reachable": False,
            "private_collections": [],
            "public_collections": [],
            "private_documents": [],
            "remote_latency_ms": 0,
            "fetched_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "error": "Clé ALBERT_API_KEY non configurée",
        }

    t0 = time.perf_counter()
    try:
        # 1. Récupérer les collections privées et publiques en parallèle
        priv_task = asyncio.wait_for(
            albert_client.list_collections(visibility="private", limit=100), timeout=8.0
        )
        pub_task = asyncio.wait_for(
            albert_client.list_collections(visibility="public", limit=100), timeout=8.0
        )
        priv_res, pub_res = await asyncio.gather(priv_task, pub_task, return_exceptions=True)

        api_reachable = True
        err_msg: Optional[str] = None

        if isinstance(priv_res, Exception):
            private_cols = []
            api_reachable = False
            err_msg = "Délai dépassé lors de la lecture des collections privées Albert API"
        else:
            private_cols = [
                c for c in (priv_res or [])
                if isinstance(c, dict) and str(c.get("visibility", "")).lower() != "public"
            ]

        if isinstance(pub_res, Exception):
            public_cols = []
        else:
            public_cols = [
                c for c in (pub_res or [])
                if isinstance(c, dict) and str(c.get("visibility", "")).lower() == "public"
            ]

        # 2. Récupérer les documents UNIQUEMENT des collections privées (en parallèle)
        private_documents: List[Dict[str, Any]] = []
        if private_cols:
            sem = asyncio.Semaphore(6)

            async def _fetch_col_docs(col: Dict[str, Any]) -> List[Dict[str, Any]]:
                cid = str(col.get("id") or "")
                if not cid:
                    return []
                async with sem:
                    try:
                        docs = await asyncio.wait_for(
                            albert_client.list_documents(collection_id=cid, limit=100),
                            timeout=6.0
                        )
                        for d in (docs or []):
                            if isinstance(d, dict) and not d.get("collection_id"):
                                d["collection_id"] = cid
                        return docs or []
                    except Exception:
                        return []

            results = await asyncio.gather(*[_fetch_col_docs(c) for c in private_cols])
            seen_doc_ids = set()
            for doc_list in results:
                for d in doc_list:
                    if not isinstance(d, dict):
                        continue
                    did = str(d.get("id") or f"{d.get('collection_id')}:{d.get('name')}")
                    if did not in seen_doc_ids:
                        seen_doc_ids.add(did)
                        private_documents.append(d)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return {
            "api_reachable": api_reachable,
            "private_collections": private_cols,
            "public_collections": public_cols,
            "private_documents": private_documents,
            "remote_latency_ms": elapsed_ms,
            "fetched_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "error": err_msg,
        }
    except Exception as e:
        return {
            "api_reachable": False,
            "private_collections": [],
            "public_collections": [],
            "private_documents": [],
            "remote_latency_ms": int((time.perf_counter() - t0) * 1000),
            "fetched_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "error": str(e),
        }


@router.get("", response_model=Dict[str, Any])
@router.get("/", response_model=Dict[str, Any])
@router.get("/overview", response_model=Dict[str, Any])
@router.get("/overview/", response_model=Dict[str, Any])
async def get_statistics_overview(
    refresh: bool = Query(False, description="Force le rafraîchissement sans utiliser le cache 30s")
):
    """
    Synthèse rapide et centrée sur les collections PRIVÉES :
    - Données distantes Albert API filtrées strictement sur vos collections privées (cache 30s)
    - Données locales disque (fichiers .md convertis, watchers, historique)
    - Activité réelle de la session serveur en cours (sans double-comptage ni bruit de polling)
    """
    t_start = time.perf_counter()
    now = time.time()
    from_cache = False

    if (
        not refresh
        and _STATS_CACHE["remote_data"] is not None
        and (now - _STATS_CACHE["timestamp"]) < _CACHE_TTL_SECONDS
    ):
        remote = _STATS_CACHE["remote_data"]
        from_cache = True
    else:
        remote = await _fetch_albert_remote_stats()
        _STATS_CACHE["timestamp"] = now
        _STATS_CACHE["remote_data"] = remote

    private_cols: List[Dict[str, Any]] = remote.get("private_collections", [])
    public_cols: List[Dict[str, Any]] = remote.get("public_collections", [])
    documents: List[Dict[str, Any]] = remote.get("private_documents", [])

    # 1. Collections Albert API (Privées en focus principal, Publiques à part)
    private_collections = len(private_cols)
    public_collections = len(public_cols)
    total_collections = private_collections + public_collections

    declared_private_docs = sum(
        int(c.get("documents") or c.get("document_count") or 0) for c in private_cols
    )

    # 2. Documents indexés (UNIQUEMENT collections privées)
    total_documents = len(documents) if documents else declared_private_docs
    format_distribution: Dict[str, int] = {}
    total_doc_size_bytes = 0
    total_chunks_count = 0
    per_collection_doc_counts: Dict[str, int] = {}

    for doc in documents:
        fname = doc.get("name", "") or doc.get("filename", "") or doc.get("title", "")
        ext = Path(fname).suffix.lower() if Path(fname).suffix else "sans ext."
        format_distribution[ext] = format_distribution.get(ext, 0) + 1

        size = doc.get("size") or doc.get("file_size") or doc.get("char_count") or 0
        total_doc_size_bytes += int(size)

        chunks = doc.get("chunks") or doc.get("chunk_count") or doc.get("nb_chunks") or 0
        total_chunks_count += int(chunks)

        col_id = str(doc.get("collection_id") or doc.get("collection") or "non_assigne")
        per_collection_doc_counts[col_id] = per_collection_doc_counts.get(col_id, 0) + 1

    # 3. Fichiers Markdown Convertis Locaux (disque local - 100% réel)
    converted_dir = settings.CONVERTED_DIR
    converted_files_count = 0
    total_converted_size_bytes = 0
    if os.path.exists(converted_dir):
        for fname in os.listdir(converted_dir):
            if fname.endswith(".md"):
                converted_files_count += 1
                try:
                    fpath = os.path.join(converted_dir, fname)
                    total_converted_size_bytes += os.path.getsize(fpath)
                except Exception:
                    pass

    # 4. Watcher Service Stats (fichiers JSON locaux - 100% réel)
    watchers = watcher_service.get_watchers()
    history = watcher_service.get_history(limit=500)
    watcher_stats = {
        "total_watchers": len(watchers),
        "active_watchers": sum(1 for w in watchers if w.get("enabled", True)),
        "total_detected": len(history),
        "processing_count": sum(1 for h in history if h.get("status") == "processing"),
        "completed_count": sum(1 for h in history if h.get("status") == "completed"),
        "error_count": sum(1 for h in history if h.get("status") == "error"),
    }

    # 5. Activité réelle de la session en cours
    session_metrics = get_session_metrics()

    # 6. Consommation de requêtes par utilisateur (hors polling automatique)
    users_usage = get_user_usage_stats()

    total_elapsed_ms = int((time.perf_counter() - t_start) * 1000)

    return {
        "status": "online",
        "scope": "private_only",
        "api_configured": bool(settings.ALBERT_API_KEY),
        "api_reachable": remote.get("api_reachable", False),
        "api_error": remote.get("error"),
        "base_url": settings.ALBERT_API_BASE_URL,
        "meta": {
            "from_cache": from_cache,
            "fetched_at": remote.get("fetched_at") or datetime.datetime.now().strftime("%H:%M:%S"),
            "load_time_ms": total_elapsed_ms,
            "remote_latency_ms": remote.get("remote_latency_ms", 0),
            "cache_ttl_seconds": int(_CACHE_TTL_SECONDS),
            "server_started_at": session_metrics.get("server_started_at", "-"),
            "documents_capped": False,
        },
        "collections": {
            "total": total_collections,
            "public": public_collections,
            "private": private_collections,
            "per_collection_docs": per_collection_doc_counts,
        },
        "documents": {
            "total": total_documents,
            "format_distribution": format_distribution,
            "total_size_bytes": total_doc_size_bytes,
            "total_size_mb": round(total_doc_size_bytes / (1024 * 1024), 2),
            "estimated_chunks": total_chunks_count,
        },
        "local_storage": {
            "converted_md_files": converted_files_count,
            "converted_size_bytes": total_converted_size_bytes,
            "converted_size_mb": round(total_converted_size_bytes / (1024 * 1024), 2),
        },
        "watchers": watcher_stats,
        "activity_metrics": {
            "total_logs": session_metrics.get("recent_logs_count", 0),
            "vision_24b_calls": session_metrics.get("vision_24b_calls", 0),
            "reranker_calls": session_metrics.get("reranker_calls", 0),
            "albert_api_requests": session_metrics.get("albert_api_requests", 0),
            "errors_count": session_metrics.get("errors_count", 0),
            "server_started_at": session_metrics.get("server_started_at", "-"),
        },
        "users_usage": users_usage,
    }
