import logging
import sys
from typing import List

# Force l'encodage UTF-8 pour sys.stdout sur Windows CMD / PowerShell
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Configuration du format des logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger("albert_admin")

import datetime
LOG_HISTORY: List[dict] = []
SERVER_STARTED_AT: str = datetime.datetime.now().strftime("%d/%m/%Y à %H:%M:%S")

# Compteurs exacts de la session en cours (sans double-comptage ni plafond à 200 logs)
SESSION_METRICS: dict = {
    "vision_24b_calls": 0,
    "reranker_calls": 0,
    "albert_api_requests": 0,
    "errors_count": 0,
}

def log_event(category: str, message: str, level: str = "INFO"):
    formatted_msg = f"[{category}] {message}"
    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
    try:
        if level == "ERROR":
            logger.error(formatted_msg)
        elif level == "WARNING":
            logger.warning(formatted_msg)
        else:
            logger.info(formatted_msg)
    except Exception:
        # Fallback si l'encodage de la console hôte bloque
        clean_msg = formatted_msg.encode("ascii", "ignore").decode("ascii")
        logger.info(clean_msg)

    # Incrémenter uniquement sur le démarrage réel d'un appel (évite le double-comptage requête + réponse)
    if level == "ERROR":
        SESSION_METRICS["errors_count"] += 1
    if category == "LLM-VISION" and "Analyse image" in message:
        SESSION_METRICS["vision_24b_calls"] += 1
    elif category == "LLM-RERANK" and ("Requête" in message or "Rerank" in message or "🚀" in message or "📡" in message):
        SESSION_METRICS["reranker_calls"] += 1
    elif category == "ALBERT-API" and ("Requête" in message or "Indexation" in message):
        SESSION_METRICS["albert_api_requests"] += 1

    LOG_HISTORY.append({
        "timestamp": timestamp,
        "category": category,
        "message": message,
        "level": level
    })
    if len(LOG_HISTORY) > 200:
        LOG_HISTORY.pop(0)

def get_session_metrics() -> dict:
    return {
        **SESSION_METRICS,
        "server_started_at": SERVER_STARTED_AT,
        "recent_logs_count": len(LOG_HISTORY),
    }

USER_USAGE_STATS: dict = {}

def record_user_request(user_id: str, endpoint: str = "", is_llm: bool = False, ip: str = ""):
    """Enregistre la consommation de requêtes par utilisateur ou client IP."""
    if not user_id:
        user_id = f"Client ({ip or '127.0.0.1'})"
    
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if user_id not in USER_USAGE_STATS:
        USER_USAGE_STATS[user_id] = {
            "user_id": user_id,
            "ip": ip or "127.0.0.1",
            "total_requests": 0,
            "llm_calls": 0,
            "rag_queries": 0,
            "last_active": timestamp
        }
    
    stats = USER_USAGE_STATS[user_id]
    stats["total_requests"] += 1
    stats["last_active"] = timestamp
    if is_llm or "rerank" in endpoint or "vision" in endpoint or "chat" in endpoint:
        stats["llm_calls"] += 1
    if "rag" in endpoint:
        stats["rag_queries"] += 1

def get_user_usage_stats() -> List[dict]:
    """Retourne la liste des statistiques de consommation d'utilisation triée par volume de requêtes."""
    return sorted(list(USER_USAGE_STATS.values()), key=lambda x: x["total_requests"], reverse=True)

def get_recent_logs() -> List[dict]:
    return LOG_HISTORY
