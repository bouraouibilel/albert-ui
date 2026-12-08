from pathlib import Path
import fnmatch
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, List

from app.services.sharepoint_client import (
    sharepoint_client,
    SharePointAuthError,
    SharePointAPIError,
)
from app.services.watcher_service import WatcherService, SUPPORTED_EXTENSIONS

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


class SharePointSimulateRequest(BaseModel):
    site_url: str = Field(..., description="URL du site SharePoint")
    drive_name: Optional[str] = Field(None, description="Nom de la bibliothèque (défaut: Documents)")
    folder_path: Optional[str] = Field("", description="Chemin du dossier distant dans la bibliothèque")
    recursive: bool = Field(True, description="Parcourir les sous-dossiers")
    deep: bool = Field(False, description="False = 1er niveau uniquement (rapide), True = parcours complet de tous les sous-dossiers et fichiers")
    filter_pattern: Optional[str] = Field("*", description="Filtre sur le nom de fichier")
    min_version_folder: Optional[str] = Field("", description="Seuil de version min. des répertoires (ex: 2024, 2024.3, 2027.0)")
    included_folders: Optional[List[str]] = Field(default_factory=list, description="Noms de répertoires de 1er niveau supplémentaires à inclure explicitement")
    max_versions_per_doc: Optional[int] = Field(3, ge=0, le=50, description="Nombre max de versions récentes par document")
    api_mode: Optional[str] = None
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


@router.post("/simulate", response_model=Dict[str, Any])
@router.post("/simulate/", response_model=Dict[str, Any])
async def simulate_sharepoint_scan(payload: SharePointSimulateRequest, request: Request):
    """
    Simulation à blanc (sans téléchargement ni indexation) des répertoires qui seront scannés.
    - `deep=False` (défaut) : inspecte uniquement le 1er niveau (quasi instantané).
    - `deep=True` : parcourt toute l'arborescence retenue et applique les filtres fichiers/versions.
    Interrompt proprement si le client annule la requête.
    """
    overrides = payload.model_dump(
        exclude={
            "site_url", "drive_name", "folder_path", "recursive", "deep",
            "filter_pattern", "min_version_folder", "included_folders", "max_versions_per_doc",
        },
        exclude_none=True,
    )
    creds = sharepoint_client.resolve_credentials(overrides)
    min_ver_raw = (payload.min_version_folder or "").strip()
    min_ver = sharepoint_client.parse_min_version_threshold(min_ver_raw)
    included_list = [str(n).strip() for n in (payload.included_folders or []) if str(n).strip()]
    included_set = {n.lower() for n in included_list}
    has_top_filter = (min_ver is not None) or bool(included_set)
    filter_pattern = (payload.filter_pattern or "*").strip() or "*"
    max_versions = payload.max_versions_per_doc if payload.max_versions_per_doc is not None else 3

    try:
        site = await sharepoint_client.resolve_site(creds, payload.site_url)
        if await request.is_disconnected():
            return {"status": "cancelled", "message": "Simulation arrêtée."}
        drive = await sharepoint_client.resolve_drive(creds, site["id"], payload.drive_name or None)
        site_base_url = site.get("site_base_url") or site.get("web_url")

        # 1. Inspecter les sous-dossiers de premier niveau (rapide : 1 seul appel)
        root_children = await sharepoint_client.list_folder_children(
            creds=creds,
            drive_id=drive["id"],
            folder_path=payload.folder_path or "",
            site_base_url=site_base_url,
        )
        top_folders = root_children.get("folders", [])
        root_files = root_children.get("files", [])
        root_files_count = len(root_files)

        retained_top_folders: List[Dict[str, Any]] = []
        ignored_top_folders: List[Dict[str, Any]] = []

        if has_top_filter:
            for f in top_folders:
                fname = f.get("name", "")
                vt = sharepoint_client.parse_version_folder(fname)
                in_manual = fname.strip().lower() in included_set
                matches_ver = (
                    min_ver is not None
                    and vt is not None
                    and sharepoint_client.compare_version_tuples(vt, min_ver) >= 0
                )
                if matches_ver or in_manual:
                    retained_top_folders.append({
                        "name": fname,
                        "path": f.get("path", fname),
                        "version": list(vt) if vt else [],
                        "manual": in_manual and not matches_ver,
                        "matches_version": matches_ver,
                        "child_count": f.get("child_count", 0),
                    })
                else:
                    if min_ver is not None:
                        reason = f"version < {min_ver_raw}" if vt is not None else "hors motif de version"
                    else:
                        reason = "non sélectionné"
                    ignored_top_folders.append({
                        "name": fname,
                        "path": f.get("path", fname),
                        "reason": reason,
                        "child_count": f.get("child_count", 0),
                    })
            retained_top_folders.sort(key=lambda x: tuple(x.get("version") or []), reverse=True)
        else:
            for f in top_folders:
                if payload.recursive:
                    retained_top_folders.append({
                        "name": f.get("name", ""),
                        "path": f.get("path", ""),
                        "manual": False,
                        "matches_version": False,
                        "child_count": f.get("child_count", 0),
                    })
                else:
                    ignored_top_folders.append({
                        "name": f.get("name", ""),
                        "path": f.get("path", ""),
                        "reason": "sous-dossiers désactivés",
                        "child_count": f.get("child_count", 0),
                    })

        # Mode rapide 1er niveau uniquement (par défaut)
        if not payload.deep:
            return {
                "status": "success",
                "mode": "top_level",
                "api_mode": creds.get("api_mode", "rest"),
                "site_name": site.get("name", ""),
                "drive_name": drive.get("name", ""),
                "folder_path": payload.folder_path or "",
                "min_version_folder": min_ver_raw,
                "included_folders": included_list,
                "max_versions_per_doc": max_versions,
                "root_files_count": root_files_count,
                "root_files_ignored": root_files_count if has_top_filter else 0,
                "retained_top_folders": retained_top_folders,
                "ignored_top_folders": ignored_top_folders,
                "scanned_directories": [],
                "stats": {
                    "retained_top_folders_count": len(retained_top_folders),
                    "ignored_top_folders_count": len(ignored_top_folders),
                    "root_files_count": root_files_count,
                },
            }

        if await request.is_disconnected():
            return {"status": "cancelled", "message": "Simulation arrêtée."}

        # 2. Mode approfondi : lister les fichiers qui seront réellement parcourus (sans rien télécharger)
        remote_files = await sharepoint_client.list_files(
            creds=creds,
            drive_id=drive["id"],
            folder_path=payload.folder_path or "",
            recursive=payload.recursive,
            site_base_url=site_base_url,
            min_version_folder=min_ver_raw or None,
            included_folders=included_list or None,
        )

        if await request.is_disconnected():
            return {"status": "cancelled", "message": "Simulation arrêtée."}

        # 3. Appliquer le filtre extensions + motif
        matching_files = []
        for rf in remote_files:
            fname = rf.get("name", "")
            if not fname or fname.startswith("~$") or fname.startswith("."):
                continue
            ext = Path(fname).suffix.lower()
            if ext not in SUPPORTED_EXTENSIONS:
                continue
            if filter_pattern != "*":
                if not (fnmatch.fnmatch(fname.lower(), filter_pattern.lower()) or (filter_pattern.lower() in fname.lower())):
                    continue
            matching_files.append(rf)

        raw_matching_count = len(matching_files)

        # 4. Appliquer déduplication inter-répertoires + Top N versions par document
        kept_files, filter_stats = WatcherService.filter_latest_document_versions(
            matching_files,
            max_versions_per_doc=max_versions,
        )

        # 5. Regrouper par répertoire pour afficher l'arborescence exacte qui sera scannée
        dirs_map: Dict[str, List[str]] = {}
        for rf in kept_files:
            rel = rf.get("relative_path") or rf.get("name") or ""
            parent = str(Path(rel).parent).replace("\\", "/")
            if parent == ".":
                parent = "(racine)"
            dirs_map.setdefault(parent, []).append(rf.get("name", ""))

        scanned_directories = [
            {
                "directory": d,
                "file_count": len(fnames),
                "sample_files": fnames[:8],
            }
            for d, fnames in sorted(dirs_map.items(), key=lambda x: x[0], reverse=True)
        ]

        return {
            "status": "success",
            "mode": "deep",
            "api_mode": creds.get("api_mode", "rest"),
            "site_name": site.get("name", ""),
            "drive_name": drive.get("name", ""),
            "folder_path": payload.folder_path or "",
            "min_version_folder": min_ver_raw,
            "max_versions_per_doc": max_versions,
            "root_files_count": root_files_count,
            "root_files_ignored": root_files_count if min_ver is not None else 0,
            "retained_top_folders": retained_top_folders,
            "ignored_top_folders": ignored_top_folders,
            "scanned_directories": scanned_directories,
            "stats": {
                "retained_top_folders_count": len(retained_top_folders),
                "ignored_top_folders_count": len(ignored_top_folders),
                "total_remote_files": len(remote_files),
                "matching_before_dedup": raw_matching_count,
                "retained_files": len(kept_files),
                "exact_dups_removed": filter_stats.get("exact_dups_removed", 0),
                "older_versions_removed": filter_stats.get("older_versions_removed", 0),
                "scanned_directories_count": len(scanned_directories),
            },
        }
    except (SharePointAuthError, SharePointAPIError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erreur lors de la simulation SharePoint : {e}")
