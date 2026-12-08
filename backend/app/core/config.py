import os
from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

# Charge explicitement les variables d'environnement du fichier backend/.env
env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), ".env")
if os.path.exists(env_path):
    load_dotenv(env_path, override=True)

class Settings(BaseSettings):
    PROJECT_NAME: str = os.getenv("APP_NAME", "Administration Albert RAG")
    APP_NAME: str = os.getenv("APP_NAME", "Administration Albert RAG")
    APP_SUBTITLE: str = os.getenv("APP_SUBTITLE", "Conversion .md & Gestion des Collections")
    APP_LOGO_TEXT: str = os.getenv("APP_LOGO_TEXT", "")
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    
    # Identifiants de la page d'authentification d'administration
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "albert2026")
    SECRET_KEY: str = os.getenv("SECRET_KEY", "albert_rag_admin_secret_key_2026")

    ALBERT_API_BASE_URL: str = os.getenv("ALBERT_API_BASE_URL", "https://albert.api.etalab.gouv.fr/v1")
    ALBERT_API_KEY: str = os.getenv("ALBERT_API_KEY", "")
    ALBERT_VISION_MODEL: str = os.getenv("ALBERT_VISION_MODEL", "mistral-small-3-2-24b-instruct-2506")
    ALBERT_VISION_TIMEOUT_SEC: float = float(os.getenv("ALBERT_VISION_TIMEOUT_SEC", "60"))
    ALBERT_VISION_MAX_CONCURRENCY: int = int(os.getenv("ALBERT_VISION_MAX_CONCURRENCY", "2"))
    ALBERT_CHAT_MODEL: str = os.getenv("ALBERT_CHAT_MODEL", "mistral-small-3-2-24b-instruct-2506")
    ALBERT_EMBEDDING_MODEL: str = os.getenv("ALBERT_EMBEDDING_MODEL", "embeddings-small")
    ALBERT_RERANK_MODEL: str = os.getenv("ALBERT_RERANK_MODEL", "bge-reranker-v2-m3")
    
    STORAGE_DIR: str = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "storage")
    UPLOAD_DIR: str = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "storage", "uploads")
    CONVERTED_DIR: str = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "storage", "converted")
    IMAGE_STORAGE_DIR: str = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "storage", "images")
    SHAREPOINT_SYNC_DIR: str = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "storage", "sharepoint_sync")
    IMAGE_BASE_URL: str = os.getenv("IMAGE_BASE_URL", "/static/images")

    # Configuration SharePoint Online (Entra ID - Authentification par certificat, lecture seule)
    SHAREPOINT_API_MODE: str = os.getenv("SHAREPOINT_API_MODE", "rest")  # "rest" (SharePoint natif) ou "graph" (Microsoft Graph)
    SHAREPOINT_TENANT_ID: str = os.getenv("SHAREPOINT_TENANT_ID", "")
    SHAREPOINT_CLIENT_ID: str = os.getenv("SHAREPOINT_CLIENT_ID", "")
    SHAREPOINT_CERT_THUMBPRINT: str = os.getenv("SHAREPOINT_CERT_THUMBPRINT", "")
    SHAREPOINT_CERT_PATH: str = os.getenv("SHAREPOINT_CERT_PATH", "")
    SHAREPOINT_CERT_PASSWORD: str = os.getenv("SHAREPOINT_CERT_PASSWORD", "")

    model_config = SettingsConfigDict(
        env_file=env_path if os.path.exists(env_path) else None,
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()

# Garantit que la clé réelle du .env est bien assignée
if not settings.ALBERT_API_KEY or settings.ALBERT_API_KEY == "ALBERT_API_KEY":
    settings.ALBERT_API_KEY = os.getenv("ALBERT_API_KEY", "")

# Assurance de la création des répertoires de stockage
os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
os.makedirs(settings.CONVERTED_DIR, exist_ok=True)
os.makedirs(settings.IMAGE_STORAGE_DIR, exist_ok=True)
os.makedirs(settings.SHAREPOINT_SYNC_DIR, exist_ok=True)
