import os
from pathlib import Path
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any

from app.core.config import settings
from app.services.watcher_service import watcher_service

router = APIRouter(prefix="/watchers", tags=["watchers"])

class SharePointWatcherConfig(BaseModel):
    api_mode: Optional[str] = Field("", description="Override mode API : '' (global), 'rest' (SharePoint natif) ou 'graph' (Microsoft Graph)")
    site_url: str = Field(..., description="URL du site SharePoint (ex: https://org.sharepoint.com/sites/MonSite)")
    drive_name: Optional[str] = Field("", description="Nom de la bibliothèque de documents (optionnel, défaut: Documents)")
    remote_folder_path: Optional[str] = Field("", description="Chemin du dossier dans la bibliothèque SharePoint")
    sync_interval_minutes: Optional[int] = Field(15, ge=1, le=1440, description="Intervalle de synchro auto en minutes")
    min_version_folder: Optional[str] = Field("", description="Version minimale des répertoires à scanner (ex: 2024, 2024.3, 2027.0 ; vide = tout)")
    included_folders: Optional[List[str]] = Field(default_factory=list, description="Noms de répertoires de 1er niveau supplémentaires à inclure")
    max_versions_per_doc: Optional[int] = Field(3, ge=0, le=50, description="Nombre max de versions récentes à conserver par document (0 = illimité, défaut: 3)")
    tenant_id: Optional[str] = Field("", description="Override Tenant ID (optionnel)")
    client_id: Optional[str] = Field("", description="Override Client ID (optionnel)")
    cert_thumbprint: Optional[str] = Field("", description="Override Cert Thumbprint (optionnel)")
    cert_path: Optional[str] = Field("", description="Override Cert Path (optionnel)")
    cert_password: Optional[str] = Field(None, description="Override Cert Password (optionnel)")


class WatcherCreateRequest(BaseModel):
    collection_id: Optional[str] = Field("", description="ID de la collection Albert cible")
    collection_name: Optional[str] = Field("", description="Nom lisible de la collection")
    source_type: Optional[str] = Field("local", description="Type de source : 'local' ou 'sharepoint'")
    folder_path: Optional[str] = Field("", description="Chemin physique absolu du répertoire à écouter (optionnel pour SharePoint)")
    filter_pattern: Optional[str] = Field("*", description="Filtre sur le nom de fichier (ex: '*PASRAU*.docx', '*.pdf', '*.pptx')")
    enabled: Optional[bool] = Field(True, description="Si l'écoute est activée immédiatement")
    is_active: Optional[bool] = Field(True, description="Alias pour enabled")
    recursive: Optional[bool] = Field(False, description="Parcourir récursivement les sous-dossiers")
    watcher_id: Optional[str] = Field(None, description="ID si mise à jour")
    sharepoint_config: Optional[SharePointWatcherConfig] = Field(None, description="Configuration SharePoint si source_type == 'sharepoint'")

class WatcherUpdateRequest(BaseModel):
    is_active: Optional[bool] = None
    enabled: Optional[bool] = None
    folder_path: Optional[str] = None
    collection_id: Optional[str] = None
    collection_name: Optional[str] = None


class BulkHistoryIdsRequest(BaseModel):
    item_ids: List[str] = Field(default_factory=list, description="Liste des IDs d'historique à traiter en masse")

# ============================================================================
# 1. ROUTES STATIQUES (DÉCLARÉES EN PREMIER POUR ÉVITER LES CONFLITS DE ROUTAGE)
# ============================================================================

@router.get("", response_model=Dict[str, Any])
@router.get("/", response_model=Dict[str, Any])
async def list_watchers():
    """
    Récupère la liste des dossiers d'écoute configurés ainsi que les statistiques globales.
    """
    watchers = watcher_service.get_watchers_public()
    history = watcher_service.get_history(limit=2000)

    total_watchers = len(watchers)
    active_watchers = sum(1 for w in watchers if w.get("enabled", True))
    
    total_detected = len(history)
    processing_count = sum(1 for h in history if h.get("status") == "processing")
    completed_count = sum(1 for h in history if h.get("status") == "completed")
    error_count = sum(1 for h in history if h.get("status") == "error")
    cancelled_count = sum(1 for h in history if h.get("status") == "cancelled")

    return {
        "watchers": watchers,
        "stats": {
            "total_watchers": total_watchers,
            "active_watchers": active_watchers,
            "total_detected": total_detected,
            "processing_count": processing_count,
            "completed_count": completed_count,
            "error_count": error_count,
            "cancelled_count": cancelled_count,
            "processing": processing_count,
            "completed": completed_count,
            "errors": error_count,
            "cancelled": cancelled_count,
        }
    }

@router.get("/stats", response_model=Dict[str, Any])
@router.get("/stats/", response_model=Dict[str, Any])
async def get_watcher_stats():
    """
    Endpoint dédié aux statistiques globales et à la liste des dossiers d'écoute.
    """
    return await list_watchers()

@router.get("/live", response_model=Dict[str, Any])
@router.get("/live/", response_model=Dict[str, Any])
async def get_live_status(
    status: Optional[str] = Query(None, description="Filtrer l'historique par statut"),
    limit: int = Query(200, ge=1, le=500)
):
    """
    Endpoint haute performance fournissant l'état complet en temps réel (stats + watchers + historique) en un seul appel.
    """
    watchers = watcher_service.get_watchers_public()
    all_history = watcher_service.get_history(limit=2000)

    total_watchers = len(watchers)
    active_watchers = sum(1 for w in watchers if w.get("enabled", True))
    
    total_detected = len(all_history)
    processing_count = sum(1 for h in all_history if h.get("status") == "processing")
    completed_count = sum(1 for h in all_history if h.get("status") == "completed")
    error_count = sum(1 for h in all_history if h.get("status") == "error")
    cancelled_count = sum(1 for h in all_history if h.get("status") == "cancelled")

    filtered_history = all_history
    if status and status.lower() != "all":
        filtered_history = [i for i in all_history if i.get("status") == status.lower()]
    filtered_history = filtered_history[:limit]

    return {
        "watchers": watchers,
        "stats": {
            "total_watchers": total_watchers,
            "active_watchers": active_watchers,
            "total_detected": total_detected,
            "processing_count": processing_count,
            "completed_count": completed_count,
            "error_count": error_count,
            "cancelled_count": cancelled_count,
            "processing": processing_count,
            "completed": completed_count,
            "errors": error_count,
            "cancelled": cancelled_count,
        },
        "history": filtered_history
    }

@router.get("/history/paged", response_model=Dict[str, Any])
@router.get("/history/paged/", response_model=Dict[str, Any])
async def get_history_paged(
    status: Optional[str] = Query(None, description="Filtrer par statut: processing, completed, error, cancelled"),
    collection_id: Optional[str] = Query(None, description="Filtrer par collection"),
    search: Optional[str] = Query(None, description="Recherche par nom de fichier, version applicative ou collection"),
    page: int = Query(1, ge=1, description="Numéro de page (1-based)"),
    page_size: int = Query(20, ge=1, le=200, description="Nombre d'éléments par page"),
):
    """
    Récupère l'historique paginé des documents indexés et en cours d'indexation.
    """
    return watcher_service.get_history_paged(
        status=status,
        collection_id=collection_id,
        search=search,
        page=page,
        page_size=page_size,
    )

@router.post("/cancel-all", response_model=Dict[str, Any])
@router.post("/cancel-all/", response_model=Dict[str, Any])
async def cancel_all_indexings(
    watcher_id: Optional[str] = Query(None, description="Limiter l'annulation à un watcher spécifique"),
    collection_id: Optional[str] = Query(None, description="Limiter l'annulation à une collection spécifique"),
):
    """
    Annule massivement toutes les indexations en cours (ainsi que les synchronisations SharePoint actives).
    """
    return watcher_service.cancel_all_processing(watcher_id=watcher_id, collection_id=collection_id)

@router.get("/history", response_model=List[Dict[str, Any]])
@router.get("/history/", response_model=List[Dict[str, Any]])
async def get_history(
    status: Optional[str] = Query(None, description="Filtrer par statut: processing, completed, error"),
    collection_id: Optional[str] = Query(None, description="Filtrer par collection"),
    limit: int = Query(200, ge=1, le=500)
):
    """
    Récupère le journal et l'état de suivi en temps réel de tous les fichiers détectés.
    """
    return watcher_service.get_history(status=status, collection_id=collection_id, limit=limit)

@router.delete("/history")
@router.delete("/history/")
async def clear_history():
    """
    Purge l'historique complet d'ingestion.
    """
    watcher_service.clear_history()
    return {"status": "success", "message": "Historique d'ingestion purgé"}

@router.post("", response_model=Dict[str, Any])
@router.post("/", response_model=Dict[str, Any])
async def create_or_update_watcher(payload: WatcherCreateRequest):
    """
    Configure ou met à jour l'écoute d'un répertoire local ou d'un dossier SharePoint (lecture seule) pour une collection Albert.
    """
    src_type = (payload.source_type or "local").strip().lower()
    folder_path = (payload.folder_path or "").strip()
    if src_type == "local" and not folder_path:
        raise HTTPException(status_code=400, detail="Le chemin du répertoire à surveiller est obligatoire.")
    if src_type == "sharepoint" and (not payload.sharepoint_config or not payload.sharepoint_config.site_url.strip()):
        raise HTTPException(status_code=400, detail="L'URL du site SharePoint est obligatoire.")

    col_id = (payload.collection_id or payload.collection_name or "default").strip()
    col_name = (payload.collection_name or "").strip()
    # Si le nom de collection est absent ou identique à un ID numérique, résoudre le vrai nom via Albert API
    if not col_name or (col_name == col_id and col_id.isdigit()):
        try:
            from app.services.albert_client import albert_client
            col_details = await albert_client.get_collection(col_id)
            if isinstance(col_details, dict) and col_details.get("name"):
                col_name = str(col_details["name"]).strip()
        except Exception:
            pass
    if not col_name:
        col_name = col_id
    is_enabled = payload.enabled if payload.enabled is not None else (payload.is_active if payload.is_active is not None else True)
    sp_dict = payload.sharepoint_config.model_dump() if payload.sharepoint_config else None

    try:
        watcher = watcher_service.create_or_update_watcher(
            collection_id=col_id,
            collection_name=col_name,
            folder_path=folder_path,
            filter_pattern=payload.filter_pattern or "*",
            enabled=is_enabled,
            recursive=payload.recursive if payload.recursive is not None else (src_type == "sharepoint"),
            watcher_id=payload.watcher_id,
            source_type=src_type,
            sharepoint_config=sp_dict,
        )
        label = "Synchronisation SharePoint (lecture seule)" if src_type == "sharepoint" else "Dossier d'écoute"
        return {
            "status": "success",
            "message": f"{label} pour la collection '{watcher.get('collection_name')}' configuré(e) avec succès",
            "watcher": watcher
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/scan-now")
@router.post("/scan-now/")
async def scan_folders_now(
    force: bool = Query(False, description="Forcer la régénération et ré-indexation des fichiers déjà traités"),
    watcher_id: Optional[str] = Query(None, description="ID d'un dossier d'écoute spécifique"),
    collection_id: Optional[str] = Query(None, description="ID ou nom d'une collection spécifique")
):
    """
    Déclenche manuellement et immédiatement un scan des dossiers d'écoute (et synchronise les sources SharePoint).
    Si force=True, régénère (.md) et ré-indexe tous les fichiers même s'ils avaient déjà été traités.
    """
    sp_results = await watcher_service.sync_all_sharepoint_watchers(
        force_download=force,
        target_watcher_id=watcher_id,
        target_collection_id=collection_id,
    )
    processed = await watcher_service.scan_all_folders(
        force_reprocess=force,
        target_watcher_id=watcher_id,
        target_collection_id=collection_id
    )
    action_label = "Régénération forcée lancée" if force else "Scan terminé"
    return {
        "status": "success",
        "message": f"{action_label}. {processed} document(s) mis en traitement (conversion .md & indexation Albert API).",
        "new_documents_count": processed,
        "sharepoint_syncs": sp_results,
    }

# ============================================================================
# 2. ROUTES DYNAMIQUES / DÉPENDANTES D'UN PARAMÈTRE D'ID (DÉCLARÉES EN SECOND)
# ============================================================================

@router.get("/history/{item_id}/markdown", response_model=Dict[str, Any])
@router.get("/history/{item_id}/markdown/", response_model=Dict[str, Any])
async def get_watcher_history_markdown(item_id: str):
    """
    Récupère le contenu du document Markdown (.md) converti issu du watcher.
    """
    history = watcher_service.get_history(limit=500)
    item = next((h for h in history if h.get("id") == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Élément d'historique introuvable")
    
    md_filename = item.get("markdown_file")
    converted_dir = settings.CONVERTED_DIR
    target_path = None

    if md_filename:
        p = os.path.join(converted_dir, md_filename)
        if os.path.exists(p):
            target_path = p

    if not target_path and os.path.exists(converted_dir):
        stem = Path(item.get("filename", "")).stem
        for fname in os.listdir(converted_dir):
            if fname.endswith(f"_{stem}.md") or fname == f"{stem}.md" or (stem and len(stem) > 3 and stem in fname and fname.endswith(".md")):
                target_path = os.path.join(converted_dir, fname)
                md_filename = fname
                break

    if not target_path or not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail=f"Fichier Markdown introuvable pour '{item.get('filename')}'.")

    with open(target_path, "r", encoding="utf-8") as f:
        content = f.read()

    stat = os.stat(target_path)
    return {
        "status": "success",
        "item_id": item_id,
        "filename": item.get("filename"),
        "markdown_file": md_filename or os.path.basename(target_path),
        "collection_id": item.get("collection_id"),
        "collection_name": item.get("collection_name"),
        "markdown_content": content,
        "char_count": len(content),
        "file_size": stat.st_size,
        "mtime": stat.st_mtime
    }

@router.post("/history/bulk-retry")
@router.post("/history/bulk-retry/")
async def bulk_retry_history_items(payload: BulkHistoryIdsRequest):
    """Reprend / relance en masse les analyses sélectionnées."""
    if not payload.item_ids:
        raise HTTPException(status_code=400, detail="Aucun élément sélectionné.")
    res = await watcher_service.bulk_retry_history_items(payload.item_ids)
    return {
        "status": "success",
        "message": f"{res['resumed_count']} analyse(s) relancée(s).",
        **res,
    }


@router.post("/history/bulk-cancel")
@router.post("/history/bulk-cancel/")
async def bulk_cancel_history_items(payload: BulkHistoryIdsRequest):
    """Annule en masse les analyses/indexations sélectionnées."""
    if not payload.item_ids:
        raise HTTPException(status_code=400, detail="Aucun élément sélectionné.")
    res = watcher_service.bulk_cancel_history_items(payload.item_ids)
    return {
        "status": "success",
        "message": f"{res['cancelled_count']} analyse(s) annulée(s).",
        **res,
    }


@router.post("/history/bulk-delete")
@router.post("/history/bulk-delete/")
async def bulk_delete_history_items(payload: BulkHistoryIdsRequest):
    """Supprime en masse les entrées d'historique sélectionnées (en annulant celles en cours)."""
    if not payload.item_ids:
        raise HTTPException(status_code=400, detail="Aucun élément sélectionné.")
    res = watcher_service.bulk_delete_history_items(payload.item_ids)
    return {
        "status": "success",
        "message": f"{res['deleted_count']} élément(s) supprimé(s) de l'historique.",
        **res,
    }


@router.post("/history/{item_id}/cancel")
@router.post("/history/{item_id}/cancel/")
async def cancel_file(item_id: str):
    """
    Annule l'indexation en cours d'un document spécifique.
    """
    res = watcher_service.cancel_history_item(item_id)
    if not res.get("cancelled"):
        raise HTTPException(status_code=400, detail=res.get("reason") or "Impossible d'annuler cet élément.")
    return {
        "status": "success",
        "message": f"Indexation annulée pour '{res.get('filename')}'",
        **res,
    }

@router.post("/history/{item_id}/retry")
@router.post("/history/{item_id}/retry/")
async def retry_file(item_id: str):
    """
    Relance la conversion (.md) et l'indexation Albert API d'un fichier spécifique.
    """
    ok = await watcher_service.retry_history_item(item_id)
    if not ok:
        raise HTTPException(status_code=400, detail="Impossible de relancer le document (fichier source introuvable ou inexistant).")
    return {"status": "success", "message": "Conversion .md et ré-indexation du document relancées avec succès"}

@router.delete("/history/{item_id}")
@router.delete("/history/{item_id}/")
async def delete_history_item(item_id: str):
    """
    Supprime une ligne d'historique de suivi (ce qui permet également au fichier d'être re-scanné).
    """
    ok = watcher_service.delete_history_item(item_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Élément d'historique introuvable")
    return {"status": "success", "message": "Élément d'historique supprimé"}

@router.post("/{watcher_id}/sync")
@router.post("/{watcher_id}/sync/")
async def sync_single_sharepoint_watcher(
    watcher_id: str,
    force: bool = Query(False, description="Forcer le re-téléchargement et la ré-indexation de tous les fichiers SharePoint")
):
    """
    Déclenche immédiatement une synchronisation unidirectionnelle (lecture seule) depuis SharePoint
    pour télécharger les nouveaux/modifiés et les indexer dans la collection cible.
    """
    try:
        result = await watcher_service.sync_sharepoint_watcher(watcher_id, force_download=force)
        if result.get("status") == "error":
            raise HTTPException(status_code=400, detail=result.get("error") or "Erreur de synchronisation SharePoint")
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.post("/{watcher_id}/rescan")
@router.post("/{watcher_id}/rescan/")
async def rescan_single_watcher(
    watcher_id: str,
    force: bool = Query(True, description="Forcer la régénération de tous les fichiers du répertoire")
):
    """
    Force la re-conversion (.md) et la ré-indexation de tous les fichiers d'un répertoire surveillé spécifique.
    """
    watchers = watcher_service.get_watchers()
    target = next((w for w in watchers if w.get("id") == watcher_id), None)
    if target and target.get("source_type") == "sharepoint":
        sp_res = await watcher_service.sync_sharepoint_watcher(watcher_id, force_download=force)
        if sp_res.get("status") == "error":
            raise HTTPException(status_code=400, detail=sp_res.get("error"))
        return {
            "status": "success",
            "message": f"Synchronisation SharePoint terminée : {sp_res.get('downloaded_count', 0)} téléchargé(s), {sp_res.get('ingested_count', 0)} mis en indexation.",
            "new_documents_count": sp_res.get("ingested_count", 0),
            "sharepoint": sp_res,
        }

    processed = await watcher_service.scan_all_folders(
        force_reprocess=force,
        target_watcher_id=watcher_id
    )
    return {
        "status": "success",
        "message": f"{processed} fichier(s) du répertoire mis en file de régénération et ré-indexation.",
        "new_documents_count": processed
    }

@router.put("/{watcher_id}")
@router.put("/{watcher_id}/")
async def update_watcher(watcher_id: str, payload: WatcherUpdateRequest):
    """
    Met à jour l'état d'un dossier d'écoute (toggle activé/pause ou modification).
    """
    updated = watcher_service.toggle_watcher(watcher_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Dossier d'écoute introuvable")
    return {
        "status": "success",
        "message": "Dossier d'écoute mis à jour",
        "watcher": updated
    }

@router.delete("/{watcher_id}")
@router.delete("/{watcher_id}/")
async def delete_watcher(watcher_id: str):
    """
    Supprime la configuration d'écoute d'un répertoire.
    """
    success = watcher_service.delete_watcher(watcher_id)
    if not success:
        raise HTTPException(status_code=404, detail="Dossier d'écoute introuvable")
    return {"status": "success", "message": f"Dossier d'écoute #{watcher_id} supprimé"}

@router.post("/{watcher_id}/toggle")
@router.post("/{watcher_id}/toggle/")
async def toggle_watcher(watcher_id: str):
    """
    Active ou met en pause l'écoute automatique d'un répertoire.
    """
    updated = watcher_service.toggle_watcher(watcher_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Dossier d'écoute introuvable")
    status_str = "activée" if updated.get("enabled") else "mise en pause"
    return {
        "status": "success",
        "message": f"Écoute du répertoire {status_str}",
        "watcher": updated
    }
