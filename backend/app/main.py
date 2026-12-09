import datetime
import json
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.core.config import settings
from app.api import collections, documents, rag, watchers, auth, stats, sharepoint
from app.services.watcher_service import watcher_service

# Import résilient du logger et du consommomètre utilisateur
try:
    from app.core.logger import get_recent_logs, get_logs_paged, record_user_request
except ImportError:
    def get_recent_logs(limit: int = 200):
        return []
    def get_logs_paged(limit: int = 100, offset: int = 0, level: str = "", search: str = ""):
        return {"items": [], "total": 0, "limit": limit, "offset": offset, "has_older": False, "has_newer": False}
    def record_user_request(*args, **kwargs):
        pass

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Démarrage du listener de surveillance automatique des dossiers en arrière-plan
    await watcher_service.start_background_listener()
    yield
    # Arrêt gracieux du listener
    await watcher_service.stop_background_listener()

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="API d'Administration pour l'ingestion, la pré-conversion Markdown (.md), et le RAG Albert API (DINUM/Etalab) pour Open WebUI",
    lifespan=lifespan,
    redirect_slashes=False
)

# Configuration CORS pour autoriser l'ensemble des domaines et reverse proxies (NGINX / MNS / F5)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def track_user_requests_middleware(request: Request, call_next):
    client_ip = request.client.host if request.client else "127.0.0.1"
    user_header = request.headers.get("x-user-id") or request.headers.get("x-user-email") or request.headers.get("x-user")
    auth_header = request.headers.get("authorization", "")

    user_id = "admin"
    if user_header:
        user_id = user_header.strip()
    elif auth_header.startswith("Bearer "):
        token = auth_header.replace("Bearer ", "").strip()
        parts = token.split(":")
        if len(parts) >= 1 and parts[0]:
            user_id = parts[0].strip()
    else:
        user_id = f"Client ({client_ip})"

    path = request.url.path
    # Exclure les fichiers statiques et les appels automatiques de polling/monitoring
    ignored_prefixes = (
        "/static",
        "/favicon.ico",
        "/api/health",
        f"{settings.API_V1_STR}/logs",
        f"{settings.API_V1_STR}/stats",
        f"{settings.API_V1_STR}/settings",
        f"{settings.API_V1_STR}/auth/verify",
        f"{settings.API_V1_STR}/watchers/stats",
        f"{settings.API_V1_STR}/watchers/history",
    )
    if path.startswith(settings.API_V1_STR) and not any(path.startswith(p) for p in ignored_prefixes):
        is_llm = "rerank" in path or "vision" in path or "chat" in path or "compare" in path
        record_user_request(user_id=user_id, endpoint=path, is_llm=is_llm, ip=client_ip)

    response = await call_next(request)
    return response

STYLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "style")

# Servir le dossier des images stockées sous /static/images/ pour récupération par Open WebUI / LLM
app.mount("/static/images", StaticFiles(directory=settings.IMAGE_STORAGE_DIR), name="static_images")
if os.path.exists(STYLE_DIR):
    app.mount("/static/style", StaticFiles(directory=STYLE_DIR), name="static_style")

# Inclusion des routeurs API
app.include_router(auth.router, prefix=settings.API_V1_STR)
app.include_router(collections.router, prefix=settings.API_V1_STR)
app.include_router(documents.router, prefix=settings.API_V1_STR)
app.include_router(rag.router, prefix=settings.API_V1_STR)
app.include_router(watchers.router, prefix=settings.API_V1_STR)
app.include_router(sharepoint.router, prefix=settings.API_V1_STR)
app.include_router(stats.router, prefix=settings.API_V1_STR)

TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "templates", "index.html")
APP_SETTINGS_PATH = os.path.join(settings.STORAGE_DIR, "app_settings.json")
BRANDING_DIR = os.path.join(settings.IMAGE_STORAGE_DIR, "branding")
ALLOWED_LOGO_EXTS = (".png", ".svg", ".jpg", ".jpeg", ".webp", ".gif", ".ico")


class AppBrandingPayload(BaseModel):
    app_name: str = Field(..., min_length=1, max_length=120)
    app_subtitle: str = Field(default="", max_length=180)
    app_logo_text: str = Field(default="", max_length=4)
    app_logo_height: int = Field(default=44, ge=24, le=120)


def _compute_logo_text(app_name: str, logo_text: str) -> str:
    cleaned = (logo_text or "").strip()
    if cleaned:
        return cleaned[:4].upper()
    name_clean = (app_name or "A").strip()
    return (name_clean[0] if name_clean else "A").upper()


def _detect_app_logo_url() -> str:
    """Détecte un logo personnalisé (uploadé dans storage/images/branding/app_logo.* ou déposé dans style/logo.*)."""
    if os.path.isdir(BRANDING_DIR):
        for ext in ALLOWED_LOGO_EXTS:
            fpath = os.path.join(BRANDING_DIR, f"app_logo{ext}")
            if os.path.isfile(fpath):
                mtime = int(os.path.getmtime(fpath))
                return f"/static/images/branding/app_logo{ext}?v={mtime}"
    if os.path.isdir(STYLE_DIR):
        for ext in ALLOWED_LOGO_EXTS:
            fpath = os.path.join(STYLE_DIR, f"logo{ext}")
            if os.path.isfile(fpath):
                mtime = int(os.path.getmtime(fpath))
                return f"/static/style/logo{ext}?v={mtime}"
    return ""


def get_app_branding() -> dict:
    data = {
        "app_name": settings.APP_NAME or "Administration Albert RAG",
        "app_subtitle": settings.APP_SUBTITLE or "Conversion .md & Gestion des Collections",
        "app_logo_text": settings.APP_LOGO_TEXT or "",
        "app_logo_height": 44,
    }
    if os.path.exists(APP_SETTINGS_PATH):
        try:
            with open(APP_SETTINGS_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                if saved.get("app_name"):
                    data["app_name"] = str(saved["app_name"]).strip()
                if "app_subtitle" in saved and saved["app_subtitle"] is not None:
                    data["app_subtitle"] = str(saved["app_subtitle"]).strip()
                if "app_logo_text" in saved and saved["app_logo_text"] is not None:
                    data["app_logo_text"] = str(saved["app_logo_text"]).strip()
                if "app_logo_height" in saved and saved["app_logo_height"] is not None:
                    try:
                        h = int(saved["app_logo_height"])
                        data["app_logo_height"] = max(24, min(120, h))
                    except (ValueError, TypeError):
                        pass
        except Exception:
            pass
    data["effective_logo_text"] = _compute_logo_text(data["app_name"], data["app_logo_text"])
    data["app_logo_url"] = _detect_app_logo_url()
    return data


def save_app_branding(payload: AppBrandingPayload) -> dict:
    os.makedirs(settings.STORAGE_DIR, exist_ok=True)
    record = {
        "app_name": payload.app_name.strip(),
        "app_subtitle": (payload.app_subtitle or "").strip(),
        "app_logo_text": (payload.app_logo_text or "").strip()[:4],
        "app_logo_height": max(24, min(120, int(payload.app_logo_height or 44))),
    }
    with open(APP_SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    record["effective_logo_text"] = _compute_logo_text(record["app_name"], record["app_logo_text"])
    record["app_logo_url"] = _detect_app_logo_url()
    return record


@app.get(f"{settings.API_V1_STR}/settings")
async def read_app_settings():
    """Retourne les paramètres de personnalisation de l'application (nom, sous-titre, logo)."""
    return get_app_branding()


@app.put(f"{settings.API_V1_STR}/settings")
async def update_app_settings(payload: AppBrandingPayload):
    """Enregistre les paramètres de personnalisation de l'application."""
    return save_app_branding(payload)


@app.post(f"{settings.API_V1_STR}/settings/logo")
async def upload_app_logo(file: UploadFile = File(...)):
    """Enregistre une image de logo personnalisée affichée en haut à gauche (et sur la page de connexion)."""
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_LOGO_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Format de logo non supporté ({ext}). Formats acceptés : {', '.join(ALLOWED_LOGO_EXTS)}",
        )
    content = await file.read()
    if not content or len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Le fichier logo est vide ou dépasse 5 Mo.")

    os.makedirs(BRANDING_DIR, exist_ok=True)
    # Supprimer les anciens logos uploadés d'autres extensions
    for old_ext in ALLOWED_LOGO_EXTS:
        old_path = os.path.join(BRANDING_DIR, f"app_logo{old_ext}")
        if os.path.isfile(old_path):
            try:
                os.unlink(old_path)
            except Exception:
                pass

    target_path = os.path.join(BRANDING_DIR, f"app_logo{ext}")
    with open(target_path, "wb") as f:
        f.write(content)

    return get_app_branding()


@app.delete(f"{settings.API_V1_STR}/settings/logo")
async def delete_app_logo():
    """Supprime le logo personnalisé uploadé pour revenir au monogramme."""
    if os.path.isdir(BRANDING_DIR):
        for old_ext in ALLOWED_LOGO_EXTS:
            old_path = os.path.join(BRANDING_DIR, f"app_logo{old_ext}")
            if os.path.isfile(old_path):
                try:
                    os.unlink(old_path)
                except Exception:
                    pass
    return get_app_branding()


@app.get("/", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
async def get_admin_ui():
    if os.path.exists(TEMPLATE_PATH):
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
            html = f.read()
        branding = get_app_branding()
        inject = f"<script>window.__APP_BRANDING__ = {json.dumps(branding, ensure_ascii=False)};</script>"
        html = html.replace("</head>", f"    {inject}\n</head>", 1)
        return html
    return "<h1>Albert RAG Admin API</h1><p>Interface indisponible.</p>"

@app.get("/api/health")
async def health_check():
    branding = get_app_branding()
    return {
        "status": "online",
        "service": branding["app_name"],
        "app_name": branding["app_name"],
        "app_subtitle": branding["app_subtitle"],
        "version": settings.VERSION,
        "docs_url": "/docs",
        "albert_api_configured": bool(settings.ALBERT_API_KEY),
        "image_base_url": settings.IMAGE_BASE_URL
    }

@app.get(f"{settings.API_V1_STR}/logs")
async def get_logs():
    """Endpoint de consultation du journal des événements et des appels LLM en temps réel."""
    return get_recent_logs()


@app.get(f"{settings.API_V1_STR}/logs/paged")
async def get_logs_history_paged(limit: int = 100, offset: int = 0, level: str = "", search: str = ""):
    """Endpoint paginé du journal des événements permettant de reculer dans l'historique."""
    return get_logs_paged(limit=limit, offset=offset, level=level, search=search)

class ModelsConfigPayload(BaseModel):
    vision: str = Field(default="", max_length=200)
    embedding: str = Field(default="", max_length=200)
    rerank: str = Field(default="", max_length=200)
    chat: str = Field(default="", max_length=200)


@app.get(f"{settings.API_V1_STR}/models/check")
async def check_albert_models(refresh: bool = False):
    """Vérifie la disponibilité des modèles Albert API (Vision, Embedding, Rerank, Chat) avec bascule auto."""
    from app.services.albert_client import albert_client
    return await albert_client.verify_and_resolve_models(force_refresh=refresh)


@app.put(f"{settings.API_V1_STR}/models/config")
async def update_albert_models_config(payload: ModelsConfigPayload):
    """Enregistre les modèles choisis par l'utilisateur pour les prochaines utilisations."""
    from app.services.albert_client import albert_client
    saved = albert_client.save_models_config(payload.model_dump())
    report = await albert_client.verify_and_resolve_models(force_refresh=True)
    return {
        "status": "success",
        "saved": saved,
        "report": report,
    }

PROJECT_ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _resolve_documentation_path() -> str:
    """Résout le chemin du fichier DOCUMENTATION.md à la racine du projet (repli sur README.md)."""
    for candidate in ("DOCUMENTATION.md", "README.md"):
        p = os.path.join(PROJECT_ROOT_DIR, candidate)
        if os.path.isfile(p):
            return p
    return ""


@app.get(f"{settings.API_V1_STR}/docs/content")
async def get_documentation_content():
    """Retourne le contenu Markdown de la documentation complète de l'outil."""
    doc_path = _resolve_documentation_path()
    if not doc_path:
        raise HTTPException(status_code=404, detail="Fichier de documentation introuvable.")
    with open(doc_path, "r", encoding="utf-8") as f:
        content = f.read()
    st = os.stat(doc_path)
    updated_at = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%d/%m/%Y à %H:%M")
    return {
        "title": "Documentation — Administration Albert RAG",
        "filename": os.path.basename(doc_path),
        "content": content,
        "updated_at": updated_at,
        "size_bytes": st.st_size,
    }


@app.get(f"{settings.API_V1_STR}/docs/download")
async def download_documentation():
    """Télécharge le fichier DOCUMENTATION.md."""
    doc_path = _resolve_documentation_path()
    if not doc_path:
        raise HTTPException(status_code=404, detail="Fichier de documentation introuvable.")
    with open(doc_path, "r", encoding="utf-8") as f:
        content = f.read()
    fname = os.path.basename(doc_path)
    return Response(
        content=content.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
