import datetime
import json
import logging
import os
import sys
from typing import Dict, Any, List

# Force l'encodage UTF-8 pour sys.stdout sur Windows CMD / PowerShell
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Configuration du format des logs (date complète jusqu'à la seconde)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%d/%m/%Y %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger("albert_admin")

STORAGE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "storage")
LOG_HISTORY_FILE = os.path.join(STORAGE_DIR, "app_logs.jsonl")
MAX_IN_MEMORY_LOGS = 2000
MAX_PERSISTED_LOGS = 5000

LOG_HISTORY: List[dict] = []
SERVER_STARTED_AT: str = datetime.datetime.now().strftime("%d/%m/%Y à %H:%M:%S")


def _load_persisted_logs():
    """Charge l'historique persistant des journaux au démarrage pour pouvoir reculer dans le temps."""
    if not os.path.exists(LOG_HISTORY_FILE):
        return
    try:
        with open(LOG_HISTORY_FILE, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-MAX_IN_MEMORY_LOGS:]
        loaded: List[dict] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and "message" in obj:
                    loaded.append(obj)
            except Exception:
                continue
        LOG_HISTORY.extend(loaded)
    except Exception:
        pass


def _append_persisted_log(entry: dict):
    try:
        os.makedirs(STORAGE_DIR, exist_ok=True)
        with open(LOG_HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


_load_persisted_logs()

# Compteurs exacts de la session en cours (sans double-comptage ni plafond)
SESSION_METRICS: dict = {
    "vision_24b_calls": 0,
    "reranker_calls": 0,
    "albert_api_requests": 0,
    "errors_count": 0,
}


def log_event(category: str, message: str, level: str = "INFO"):
    formatted_msg = f"[{category}] {message}"
    now = datetime.datetime.now()
    timestamp = now.strftime("%d/%m/%Y %H:%M:%S")
    iso_ts = now.isoformat(timespec="seconds")
    try:
        if level == "ERROR":
            logger.error(formatted_msg)
        elif level == "WARNING":
            logger.warning(formatted_msg)
        else:
            logger.info(formatted_msg)
    except Exception:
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

    entry = {
        "timestamp": timestamp,
        "iso_ts": iso_ts,
        "category": category,
        "message": message,
        "level": level,
    }
    LOG_HISTORY.append(entry)
    if len(LOG_HISTORY) > MAX_IN_MEMORY_LOGS:
        del LOG_HISTORY[: len(LOG_HISTORY) - MAX_IN_MEMORY_LOGS]
    _append_persisted_log(entry)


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
            "last_active": timestamp,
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


def get_recent_logs(limit: int = 200) -> List[dict]:
    return LOG_HISTORY[-limit:]


def get_logs_paged(
    limit: int = 100,
    offset: int = 0,
    level: str = "",
    search: str = "",
) -> Dict[str, Any]:
    """
    Retourne une fenêtre paginée de l'historique des journaux (du plus récent vers le plus ancien).
    - offset=0 : les `limit` événements les plus récents (affichés dans l'ordre chronologique).
    - offset=100 : recule de 100 événements dans l'historique, etc.
    """
    all_logs: List[dict] = []
    if os.path.exists(LOG_HISTORY_FILE):
        try:
            with open(LOG_HISTORY_FILE, "r", encoding="utf-8", errors="ignore") as f:
                raw_lines = f.readlines()[-MAX_PERSISTED_LOGS:]
            for line in raw_lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and "message" in obj:
                        all_logs.append(obj)
                except Exception:
                    continue
        except Exception:
            all_logs = list(LOG_HISTORY)
    else:
        all_logs = list(LOG_HISTORY)

    if level and level.upper() != "ALL":
        lvl = level.upper()
        all_logs = [l for l in all_logs if str(l.get("level", "")).upper() == lvl]

    if search and search.strip():
        q = search.strip().lower()
        all_logs = [
            l for l in all_logs
            if q in str(l.get("message", "")).lower()
            or q in str(l.get("category", "")).lower()
            or q in str(l.get("timestamp", "")).lower()
        ]

    total = len(all_logs)
    limit = max(10, min(int(limit or 100), 500))
    offset = max(0, int(offset or 0))
    if offset >= total and total > 0:
        offset = max(0, total - limit)

    # Tranche depuis la fin (offset=0 => les `limit` derniers)
    end_idx = max(0, total - offset)
    start_idx = max(0, end_idx - limit)
    page_items = all_logs[start_idx:end_idx]

    return {
        "items": page_items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "start_rank": start_idx + 1 if page_items else 0,
        "end_rank": end_idx,
        "has_older": start_idx > 0,
        "has_newer": offset > 0,
    }
