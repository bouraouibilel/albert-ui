from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any

from app.services.sharepoint_client import (
    sharepoint_client,
    SharePointAuthError,
    SharePointAPIError,
)

router = APIRouter(prefix="/sharepoint", tags=["sharepoint"])


class SharePointGlobalConfigRequest(BaseModel):
    api_mode: Optional[str] = Field("rest", description="Mode API : 'rest' (SharePoint natif sans Graph) ou 'graph' (Microsoft Graph)")
    tenant_id: str = Field("", description="ID du tenant Microsoft Entra ID (Azure AD)")
    client_id: str = Field("", description="Application (client) ID de l'App Registration")
    cert_thumbprint: str = Field("", description="Empreinte SHA-1 (thumbprint) du certificat")
    cert_path: str = Field("", description="Chemin absolu sur le serveur vers le certificat (.pem / .pfx / .p12)")
    cert_password: Optional[str] = Field(None, description="Mot de passe du certificat si chiffré (optionnel)")
    test_site_url: Optional[str] = Field("", description="URL du site SharePoint mémorisée pour les tests (optionnel)")


class SharePointTestRequest(BaseModel):
    api_mode: Optional[str] = Field(None, description="Mode API à tester : 'rest' ou 'graph'")
    tenant_id: Optional[str] = None
    client_id: Optional[str] = None
    cert_thumbprint: Optional[str] = None
    cert_path: Optional[str] = None
    cert_password: Optional[str] = None
    site_url: Optional[str] = Field(None, description="URL du site SharePoint à vérifier en lecture (requis en mode REST)")


class SharePointBrowseRequest(BaseModel):
    site_url: str = Field(..., description="URL du site SharePoint (ex: https://org.sharepoint.com/sites/MonSite)")
    drive_name: Optional[str] = Field(None, description="Nom ou ID de la bibliothèque de documents (défaut: Documents)")
    folder_path: Optional[str] = Field("", description="Chemin relatif du dossier dans la bibliothèque")
    api_mode: Optional[str] = Field(None, description="Mode API : 'rest' ou 'graph' (défaut: config globale)")
    tenant_id: Optional[str] = None
    client_id: Optional[str] = None
    cert_thumbprint: Optional[str] = None
    cert_path: Optional[str] = None
    cert_password: Optional[str] = None


@router.get("/config", response_model=Dict[str, Any])
@router.get("/config/", response_model=Dict[str, Any])
async def get_sharepoint_config():
    """Récupère la configuration globale SharePoint (Entra ID par certificat), sans exposer le mot de passe."""
    return sharepoint_client.get_public_global_config()


@router.put("/config", response_model=Dict[str, Any])
@router.put("/config/", response_model=Dict[str, Any])
async def update_sharepoint_config(payload: SharePointGlobalConfigRequest):
    """Enregistre la configuration globale SharePoint (tenant_id, client_id, cert_thumbprint, cert_path)."""
    saved = sharepoint_client.save_global_config(payload.model_dump())
    return {
        "status": "success",
        "message": "Configuration globale SharePoint enregistrée avec succès.",
        "config": saved,
    }


@router.post("/test", response_model=Dict[str, Any])
@router.post("/test/", response_model=Dict[str, Any])
async def test_sharepoint_connection(payload: SharePointTestRequest):
    """
    Teste l'authentification Entra ID par certificat et (si site_url fourni) l'accès en lecture seule au site SharePoint.
    """
    overrides = payload.model_dump(exclude={"site_url"}, exclude_none=True)
    creds = sharepoint_client.resolve_credentials(overrides)
    try:
        return await sharepoint_client.test_connection(creds, site_url=payload.site_url)
    except (SharePointAuthError, SharePointAPIError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur inattendue lors du test SharePoint : {e}")


@router.post("/browse", response_model=Dict[str, Any])
@router.post("/browse/", response_model=Dict[str, Any])
async def browse_sharepoint_folder(payload: SharePointBrowseRequest):
    """
    Explore un site SharePoint en lecture seule : liste les bibliothèques (drives) ainsi que
    les sous-dossiers et fichiers du répertoire sélectionné.
    """
    overrides = payload.model_dump(exclude={"site_url", "drive_name", "folder_path"}, exclude_none=True)
    creds = sharepoint_client.resolve_credentials(overrides)
    try:
        site = await sharepoint_client.resolve_site(creds, payload.site_url)
        drives = await sharepoint_client.list_drives(creds, site["id"])
        current_drive = await sharepoint_client.resolve_drive(creds, site["id"], payload.drive_name)
        children = await sharepoint_client.list_folder_children(
            creds=creds,
            drive_id=current_drive["id"],
            folder_path=payload.folder_path or "",
            site_base_url=site.get("site_base_url") or site.get("web_url"),
        )
        return {
            "status": "success",
            "api_mode": creds.get("api_mode", "rest"),
            "site": site,
            "drives": drives,
            "current_drive": current_drive,
            "folder_path": children["folder_path"],
            "folders": children["folders"],
            "files": children["files"],
        }
    except (SharePointAuthError, SharePointAPIError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur lors de l'exploration SharePoint : {e}")
