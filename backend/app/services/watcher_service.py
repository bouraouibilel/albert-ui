import os
import re
import sys
import json
import uuid
import time
import asyncio
import fnmatch
import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple

from app.core.config import settings
from app.core.logger import log_event
from app.services.converter import DocumentConverter
from app.services.albert_client import albert_client
from app.services.sharepoint_client import sharepoint_client

WATCHERS_CONFIG_FILE = os.path.join(settings.STORAGE_DIR, "watchers_config.json")
WATCHERS_HISTORY_FILE = os.path.join(settings.STORAGE_DIR, "watchers_history.json")
SHAREPOINT_SYNC_STATE_FILE = os.path.join(settings.STORAGE_DIR, "sharepoint_sync_state.json")
SUPPORTED_EXTENSIONS = {'.pdf', '.docx', '.doc', '.pptx', '.ppt', '.xlsx', '.xls', '.html', '.htm', '.txt', '.md'}

class WatcherService:
    """
    Service d'écoute automatique en arrière-plan pour surveiller un ou plusieurs répertoires (un par collection),
    détecter immédiatement TOUS les nouveaux documents et les traiter de manière concurrente et non-bloquante.
    """
    def __init__(self):
        self._is_running = False
        self._is_shutting_down = False
        self._task: Optional[asyncio.Task] = None
        self._scan_lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(2)  # Jusqu'à 2 conversions en parallèle pour ne pas saturer l'API
        self._active_file_keys: Set[Tuple[str, int, int]] = set()
        self._active_task_ids: Set[str] = set()
        self._active_tasks: Dict[str, asyncio.Task] = {}
        self._active_item_meta: Dict[str, Dict[str, Any]] = {}
        self._cancelled_task_ids: Set[str] = set()
        self._sp_syncing_ids: Set[str] = set()
        self._cancel_sp_sync_ids: Set[str] = set()
        self._last_recovery_summary: Dict[str, Any] = {}
        self._ensure_storage_files()

    @staticmethod
    def _write_json_atomic(path: str, data: Any):
        """Écriture atomique JSON (fichier temporaire + os.replace) pour éviter toute corruption en cas d'arrêt brutal."""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except Exception:
                pass
            raise

    def _load_all_history(self) -> List[Dict[str, Any]]:
        """Charge l'intégralité de l'historique sans troncature."""
        self._ensure_storage_files()
        try:
            with open(WATCHERS_HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception as e:
            log_event("WATCHER", f"⚠️ Erreur lecture historique watchers: {e}", level="WARNING")
            return []

    def _ensure_storage_files(self):
        os.makedirs(settings.STORAGE_DIR, exist_ok=True)
        os.makedirs(settings.SHAREPOINT_SYNC_DIR, exist_ok=True)
        if not os.path.exists(WATCHERS_CONFIG_FILE):
            with open(WATCHERS_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump([], f, indent=2)
        if not os.path.exists(WATCHERS_HISTORY_FILE):
            with open(WATCHERS_HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump([], f, indent=2)
        if not os.path.exists(SHAREPOINT_SYNC_STATE_FILE):
            with open(SHAREPOINT_SYNC_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump({}, f, indent=2)

    def _get_sp_sync_state(self) -> Dict[str, Dict[str, Any]]:
        self._ensure_storage_files()
        try:
            with open(SHAREPOINT_SYNC_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_sp_sync_state(self, state: Dict[str, Dict[str, Any]]):
        self._ensure_storage_files()
        self._write_json_atomic(SHAREPOINT_SYNC_STATE_FILE, state)

    @staticmethod
    def sanitize_watcher_for_api(watcher: Dict[str, Any]) -> Dict[str, Any]:
        """Retourne une copie du watcher sans exposer cert_password en clair."""
        copy = dict(watcher)
        if isinstance(copy.get("sharepoint_config"), dict):
            sp_copy = dict(copy["sharepoint_config"])
            has_pwd = bool(sp_copy.pop("cert_password", ""))
            has_thumb = bool(sp_copy.get("cert_thumbprint", ""))
            sp_copy["has_cert_password"] = has_pwd
            sp_copy["has_cert_thumbprint"] = has_thumb
            copy["sharepoint_config"] = sp_copy
        return copy

    def get_watchers_public(self) -> List[Dict[str, Any]]:
        return [self.sanitize_watcher_for_api(w) for w in self.get_watchers()]

    def get_watchers(self) -> List[Dict[str, Any]]:
        self._ensure_storage_files()
        try:
            with open(WATCHERS_CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log_event("WATCHER", f"⚠️ Erreur lecture config watchers: {e}", level="WARNING")
            return []

    def save_watchers(self, watchers: List[Dict[str, Any]]):
        self._ensure_storage_files()
        self._write_json_atomic(WATCHERS_CONFIG_FILE, watchers)

    @staticmethod
    def extract_app_info_from_path(
        file_path: str,
        base_folder: str = "",
        collection_name: str = "",
    ) -> Tuple[str, str]:
        """
        Extrait (app_name, app_version) depuis le chemin du fichier :
        - app_version : le répertoire de version (ex: '2027.1', '2026.x', 'v2027.2')
        - app_name    : le nom du répertoire parent qui contient le répertoire de version
                        (ex: 'PROJ1' dans '.../PROJ1/2027.1/01 - DAG/doc.docx'),
                        ou à défaut `collection_name` si le parent est un dossier technique.
        """
        generic_folders = {
            "sharepoint_sync", "storage", "uploads", "converted", "documents",
            "shared documents", "documents partages", "documents partagés",
            "general", "général", "default", "root", "backend", "app",
        }
        fallback_app = (collection_name or "").strip()
        if not file_path:
            return fallback_app, ""
        try:
            p = Path(file_path)
            all_parts = list(p.parent.parts)
            for idx, seg in enumerate(all_parts):
                if sharepoint_client.parse_version_folder(seg) is not None:
                    app_version = seg.strip()
                    app_name = ""
                    if idx > 0:
                        parent_seg = all_parts[idx - 1].strip()
                        p_low = parent_seg.lower()
                        is_drive = parent_seg.endswith(":") or parent_seg in ("/", "\\")
                        is_watcher_id = p_low.startswith("watch_")
                        if parent_seg and not is_drive and not is_watcher_id and p_low not in generic_folders:
                            app_name = parent_seg
                    return (app_name or fallback_app), app_version
        except Exception:
            pass
        return fallback_app, ""

    @staticmethod
    def extract_app_version_from_path(file_path: str, base_folder: str = "") -> str:
        """Extrait uniquement la version applicative (ex: '2027.1') depuis le chemin."""
        _, app_ver = WatcherService.extract_app_info_from_path(file_path, base_folder=base_folder)
        return app_ver

    def _enrich_history_app_version(self, item: Dict[str, Any]) -> Dict[str, Any]:
        col_name = str(item.get("collection_name") or "").strip()
        inferred_app, inferred_ver = self.extract_app_info_from_path(
            item.get("file_path", ""),
            collection_name=col_name,
        )
        if not item.get("app_version") and inferred_ver:
            item["app_version"] = inferred_ver
        if not item.get("app_name"):
            item["app_name"] = inferred_app or col_name
        return item

    def get_history(self, status: Optional[str] = None, collection_id: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        self._ensure_storage_files()
        try:
            with open(WATCHERS_HISTORY_FILE, "r", encoding="utf-8") as f:
                items = json.load(f)
            
            if status and status.lower() != "all":
                items = [i for i in items if i.get("status") == status.lower()]
            if collection_id:
                items = [i for i in items if str(i.get("collection_id")) == str(collection_id)]
                
            items.sort(key=lambda x: x.get("detected_at", ""), reverse=True)
            sliced = items[:limit]
            return [self._enrich_history_app_version(i) for i in sliced]
        except Exception as e:
            log_event("WATCHER", f"⚠️ Erreur lecture historique watchers: {e}", level="WARNING")
            return []

    def get_history_paged(
        self,
        status: Optional[str] = None,
        collection_id: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """Retourne l'historique paginé et filtrable des documents indexés / en cours d'indexation."""
        self._ensure_storage_files()
        try:
            with open(WATCHERS_HISTORY_FILE, "r", encoding="utf-8") as f:
                items = json.load(f)
        except Exception as e:
            log_event("WATCHER", f"⚠️ Erreur lecture historique watchers: {e}", level="WARNING")
            items = []

        # Construire la liste des applications/collections disponibles avant filtrage
        apps_map: Dict[str, str] = {}
        for w in self.get_watchers():
            cid = str(w.get("collection_id") or w.get("collection_name") or "").strip()
            cname = str(w.get("collection_name") or cid).strip()
            if cid:
                apps_map[cid] = cname
        for it in items:
            cid = str(it.get("collection_id") or it.get("collection_name") or "").strip()
            cname = str(it.get("collection_name") or cid).strip()
            if cid and cid not in apps_map:
                apps_map[cid] = cname

        if status and status.lower() != "all":
            items = [i for i in items if i.get("status") == status.lower()]
        if collection_id and collection_id.lower() != "all":
            cid_q = str(collection_id).strip().lower()
            items = [
                i for i in items
                if str(i.get("collection_id") or "").strip().lower() == cid_q
                or str(i.get("collection_name") or "").strip().lower() == cid_q
            ]

        items = [self._enrich_history_app_version(i) for i in items]

        if search and search.strip():
            q = search.strip().lower()
            items = [
                i for i in items
                if q in str(i.get("filename", "")).lower()
                or q in str(i.get("app_version", "")).lower()
                or q in str(i.get("app_name", "")).lower()
                or q in str(i.get("collection_name", "")).lower()
                or q in str(i.get("progress_step", "")).lower()
            ]

        items.sort(key=lambda x: x.get("detected_at", ""), reverse=True)
        total = len(items)
        page_size = max(1, min(int(page_size or 20), 200))
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(int(page or 1), total_pages))
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "items": items[start:end],
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "available_collections": [
                {"id": cid, "name": cname}
                for cid, cname in sorted(apps_map.items(), key=lambda x: x[1].lower())
            ],
        }

    def save_history(self, history: List[Dict[str, Any]]):
        self._ensure_storage_files()
        self._write_json_atomic(WATCHERS_HISTORY_FILE, history)

    def _update_history_item(self, item_id: str, updates: Dict[str, Any]):
        history = self._load_all_history()
        found = False
        for item in history:
            if item.get("id") == item_id:
                item.update(updates)
                found = True
                break
        if not found and "id" in updates:
            history.insert(0, updates)
        self.save_history(history)

    def create_or_update_watcher(
        self, 
        collection_id: str, 
        collection_name: str, 
        folder_path: str = "", 
        filter_pattern: str = "*", 
        enabled: bool = True, 
        recursive: bool = False,
        watcher_id: Optional[str] = None,
        source_type: str = "local",
        sharepoint_config: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        watchers = self.get_watchers()
        src_type = (source_type or "local").strip().lower()
        if src_type not in {"local", "sharepoint"}:
            raise ValueError(f"Type de source invalide : '{src_type}' (attendu: 'local' ou 'sharepoint')")

        is_new = not watcher_id
        if is_new:
            watcher_id = f"watch_{str(uuid.uuid4())[:8]}"

        existing_watcher = None
        if not is_new:
            for w in watchers:
                if w.get("id") == watcher_id:
                    existing_watcher = w
                    break
            if not existing_watcher:
                raise ValueError(f"Watcher #{watcher_id} introuvable")

        cleaned_sp_cfg: Optional[Dict[str, Any]] = None
        if src_type == "sharepoint":
            sp_in = sharepoint_config or {}
            site_url = (sp_in.get("site_url") or "").strip()
            if not site_url:
                raise ValueError("L'URL du site SharePoint (site_url) est obligatoire.")
            sync_interval = int(sp_in.get("sync_interval_minutes") or 15)
            if sync_interval < 1:
                sync_interval = 1

            prev_pwd = ""
            prev_thumb = ""
            if existing_watcher and isinstance(existing_watcher.get("sharepoint_config"), dict):
                prev_pwd = existing_watcher["sharepoint_config"].get("cert_password", "")
                prev_thumb = existing_watcher["sharepoint_config"].get("cert_thumbprint", "")

            raw_pwd = sp_in.get("cert_password")
            effective_pwd = prev_pwd if (raw_pwd is None or raw_pwd == "********") else str(raw_pwd)

            raw_thumb = sp_in.get("cert_thumbprint")
            effective_thumb = (
                prev_thumb
                if (raw_thumb is None or str(raw_thumb).strip() == "********")
                else sharepoint_client.normalize_thumbprint(str(raw_thumb))
            )

            raw_mode = (sp_in.get("api_mode") or "").strip().lower()
            cleaned_mode = raw_mode if raw_mode in {"rest", "graph"} else ""

            raw_max_ver = sp_in.get("max_versions_per_doc")
            try:
                max_versions_per_doc = int(raw_max_ver) if raw_max_ver is not None and str(raw_max_ver).strip() != "" else 3
            except (ValueError, TypeError):
                max_versions_per_doc = 3
            if max_versions_per_doc < 0:
                max_versions_per_doc = 0

            raw_included = sp_in.get("included_folders") or []
            if isinstance(raw_included, str):
                included_folders = [x.strip() for x in raw_included.split(",") if x.strip()]
            elif isinstance(raw_included, list):
                included_folders = [str(x).strip() for x in raw_included if str(x).strip()]
            else:
                included_folders = []

            cleaned_sp_cfg = {
                "api_mode": cleaned_mode,
                "site_url": site_url,
                "drive_name": (sp_in.get("drive_name") or "").strip(),
                "remote_folder_path": (sp_in.get("remote_folder_path") or "").strip().strip("/"),
                "sync_interval_minutes": sync_interval,
                "min_version_folder": (sp_in.get("min_version_folder") or "").strip(),
                "included_folders": included_folders,
                "max_versions_per_doc": max_versions_per_doc,
                "tenant_id": (sp_in.get("tenant_id") or "").strip(),
                "client_id": (sp_in.get("client_id") or "").strip(),
                "cert_thumbprint": effective_thumb,
                "cert_path": (sp_in.get("cert_path") or "").strip(),
                "cert_password": effective_pwd,
            }

            # Dossier miroir local en lecture seule pour stocker les fichiers téléchargés depuis SharePoint
            raw_folder = (folder_path or "").strip()
            if not raw_folder:
                clean_path = os.path.normpath(os.path.join(settings.SHAREPOINT_SYNC_DIR, watcher_id))
            else:
                clean_path = os.path.normpath(raw_folder)
        else:
            raw_folder = (folder_path or "").strip()
            if not raw_folder:
                raise ValueError("Le chemin du répertoire à surveiller est obligatoire.")
            clean_path = os.path.normpath(raw_folder)

        # Créer le répertoire physique s'il n'existe pas
        try:
            os.makedirs(clean_path, exist_ok=True)
        except Exception as e:
            log_event("WATCHER", f"⚠️ Impossible de créer le dossier surveillé '{clean_path}': {e}", level="WARNING")

        if is_new:
            watcher = {
                "id": watcher_id,
                "source_type": src_type,
                "collection_id": str(collection_id),
                "collection_name": collection_name or f"Collection {collection_id}",
                "folder_path": clean_path,
                "filter_pattern": filter_pattern or "*",
                "enabled": bool(enabled),
                "recursive": bool(recursive),
                "created_at": datetime.datetime.now().isoformat(),
                "last_scan_at": None,
                "total_processed": 0
            }
            if cleaned_sp_cfg is not None:
                watcher["sharepoint_config"] = cleaned_sp_cfg
                watcher["last_sync_at"] = None
                watcher["last_sync_status"] = "idle"
                watcher["last_sync_error"] = None
                watcher["last_sync_downloaded"] = 0
                watcher["last_sync_remote_count"] = 0
            watchers.append(watcher)
            if src_type == "sharepoint":
                log_event("SHAREPOINT", f"☁️ Nouvelle synchronisation SharePoint (lecture seule) créée : '{cleaned_sp_cfg['site_url']}' / '{cleaned_sp_cfg['remote_folder_path'] or '/'}' -> Collection '{collection_name}' (ID: {collection_id})")
            else:
                log_event("WATCHER", f"📁 Nouveau dossier d'écoute créé : '{clean_path}' -> Collection '{collection_name}' (ID: {collection_id})")
        else:
            existing_watcher.update({
                "source_type": src_type,
                "collection_id": str(collection_id),
                "collection_name": collection_name or existing_watcher.get("collection_name"),
                "folder_path": clean_path,
                "filter_pattern": filter_pattern or "*",
                "enabled": bool(enabled),
                "recursive": bool(recursive)
            })
            if cleaned_sp_cfg is not None:
                existing_watcher["sharepoint_config"] = cleaned_sp_cfg
                existing_watcher["last_sync_error"] = None
                existing_watcher.setdefault("last_sync_status", "idle")
            else:
                existing_watcher.pop("sharepoint_config", None)
                existing_watcher.pop("last_sync_error", None)
                existing_watcher.pop("last_sync_status", None)
            watcher = existing_watcher
            if src_type == "sharepoint":
                log_event("SHAREPOINT", f"✏️ Synchronisation SharePoint #{watcher_id} mise à jour : '{cleaned_sp_cfg['site_url']}' / '{cleaned_sp_cfg['remote_folder_path'] or '/'}'")
            else:
                log_event("WATCHER", f"✏️ Dossier d'écoute #{watcher_id} mis à jour : '{clean_path}'")

        self.save_watchers(watchers)
        # Déclencher immédiatement la synchro SharePoint ou le scan local
        try:
            loop = asyncio.get_running_loop()
            if src_type == "sharepoint" and bool(enabled):
                loop.create_task(self.sync_sharepoint_watcher(watcher_id))
            else:
                loop.create_task(self.scan_all_folders())
        except RuntimeError:
            pass
        return self.sanitize_watcher_for_api(watcher)

    def delete_watcher(self, watcher_id: str) -> bool:
        watchers = self.get_watchers()
        new_watchers = [w for w in watchers if w.get("id") != watcher_id]
        if len(new_watchers) != len(watchers):
            self.save_watchers(new_watchers)
            sp_state = self._get_sp_sync_state()
            if watcher_id in sp_state:
                sp_state.pop(watcher_id, None)
                self._save_sp_sync_state(sp_state)
            log_event("WATCHER", f"🗑️ Dossier d'écoute #{watcher_id} supprimé")
            return True
        return False

    def toggle_watcher(self, watcher_id: str) -> Optional[Dict[str, Any]]:
        watchers = self.get_watchers()
        target = None
        for w in watchers:
            if w.get("id") == watcher_id:
                w["enabled"] = not w.get("enabled", True)
                target = w
                break
        if target:
            self.save_watchers(watchers)
            status_txt = "ACTIVÉ" if target["enabled"] else "EN PAUSE"
            log_event("WATCHER", f"🔄 Dossier d'écoute #{watcher_id} ({target.get('collection_name')}) -> {status_txt}")
            if target["enabled"]:
                try:
                    loop = asyncio.get_running_loop()
                    if target.get("source_type") == "sharepoint":
                        loop.create_task(self.sync_sharepoint_watcher(watcher_id))
                    else:
                        loop.create_task(self.scan_all_folders())
                except RuntimeError:
                    pass
            return self.sanitize_watcher_for_api(target)
        return None

    def delete_history_item(self, item_id: str) -> bool:
        history = self.get_history(limit=2000)
        new_history = [h for h in history if h.get("id") != item_id]
        if len(new_history) != len(history):
            self.save_history(new_history)
            return True
        return False

    def bulk_cancel_history_items(self, item_ids: List[str]) -> Dict[str, Any]:
        """Annule en masse une liste d'analyses/indexations en cours."""
        target_ids = {str(i).strip() for i in (item_ids or []) if str(i).strip()}
        if not target_ids:
            return {"cancelled_count": 0, "skipped_count": 0, "cancelled_ids": []}

        history = self.get_history(limit=2000)
        cancelled_ids: List[str] = []
        skipped_count = 0
        now_iso = datetime.datetime.now().isoformat()

        for h in history:
            hid = str(h.get("id") or "")
            if hid not in target_ids:
                continue

            self._cancelled_task_ids.add(hid)
            task = self._active_tasks.get(hid)
            task_running = bool(task and not task.done())
            if task_running:
                task.cancel()

            meta = self._active_item_meta.pop(hid, None)
            if meta and meta.get("file_key") in self._active_file_keys:
                self._active_file_keys.discard(meta["file_key"])
            self._active_task_ids.discard(hid)

            if h.get("status") == "processing" or task_running:
                h.update({
                    "status": "cancelled",
                    "progress_step": "Annulé",
                    "error_message": None,
                    "completed_at": now_iso,
                })
                cancelled_ids.append(hid)
            else:
                skipped_count += 1

        if cancelled_ids:
            self.save_history(history)
            log_event(
                "WATCHER",
                f"🛑 [ANNULATION EN MASSE] {len(cancelled_ids)} analyse(s) annulée(s) sur {len(target_ids)} sélectionnée(s).",
                level="WARNING",
            )

        return {
            "cancelled_count": len(cancelled_ids),
            "skipped_count": skipped_count,
            "cancelled_ids": cancelled_ids,
        }

    def bulk_delete_history_items(self, item_ids: List[str]) -> Dict[str, Any]:
        """Supprime en masse une liste d'entrées de l'historique (en annulant d'abord celles en cours)."""
        target_ids = {str(i).strip() for i in (item_ids or []) if str(i).strip()}
        if not target_ids:
            return {"deleted_count": 0, "cancelled_count": 0}

        # Annuler proprement toute tâche en cours parmi les éléments sélectionnés
        cancel_res = self.bulk_cancel_history_items(list(target_ids))

        history = self.get_history(limit=2000)
        new_history = [h for h in history if str(h.get("id") or "") not in target_ids]
        deleted_count = len(history) - len(new_history)
        if deleted_count > 0:
            self.save_history(new_history)
            log_event(
                "WATCHER",
                f"🗑️ [SUPPRESSION EN MASSE] {deleted_count} entrée(s) retirée(s) de l'historique d'ingestion.",
            )

        return {
            "deleted_count": deleted_count,
            "cancelled_count": cancel_res.get("cancelled_count", 0),
        }

    async def bulk_retry_history_items(self, item_ids: List[str]) -> Dict[str, Any]:
        """Reprend / relance en masse l'analyse et l'indexation des éléments sélectionnés."""
        target_ids = [str(i).strip() for i in (item_ids or []) if str(i).strip()]
        if not target_ids:
            return {"resumed_count": 0, "skipped_count": 0, "resumed_ids": []}

        history = self.get_history(limit=2000)
        by_id = {str(h.get("id") or ""): h for h in history}

        resumed_ids: List[str] = []
        skipped_count = 0
        for hid in target_ids:
            item = by_id.get(hid)
            if not item or item.get("status") == "processing":
                skipped_count += 1
                continue
            ok = await self.retry_history_item(hid)
            if ok:
                resumed_ids.append(hid)
            else:
                skipped_count += 1

        if resumed_ids:
            log_event(
                "WATCHER",
                f"▶️ [REPRISE EN MASSE] {len(resumed_ids)} analyse(s) relancée(s) sur {len(target_ids)} sélectionnée(s).",
            )
        return {
            "resumed_count": len(resumed_ids),
            "skipped_count": skipped_count,
            "resumed_ids": resumed_ids,
        }

    def clear_history(self):
        """Purge l'intégralité de l'historique d'ingestion automatique."""
        self.save_history([])
        log_event("WATCHER", "🧹 Historique d'ingestion automatique purgé (tous les fichiers pourront être re-scannés).")

    def remove_history_by_document(self, document_id: str, filename: Optional[str] = None) -> int:
        """
        Supprime de l'historique du watcher les entrées liées à un document supprimé d'une collection,
        afin de permettre sa régénération immédiate lors du prochain scan.
        """
        history = self.get_history(limit=500)
        doc_id_str = str(document_id or "")
        fname_clean = (filename or "").strip().lower()
        fname_stem = Path(fname_clean).stem if fname_clean else ""

        remaining = []
        removed_count = 0
        for h in history:
            h_doc_id = str(h.get("albert_document_id") or "")
            h_fname = (h.get("filename") or "").strip().lower()
            h_md = (h.get("markdown_file") or "").strip().lower()
            match_id = bool(doc_id_str and (h_doc_id == doc_id_str or h.get("id") == doc_id_str))
            match_name = bool(fname_clean and (h_fname == fname_clean or h_md == fname_clean or (fname_stem and Path(h_fname).stem == fname_stem)))
            if match_id or match_name:
                removed_count += 1
            else:
                remaining.append(h)

        if removed_count > 0:
            self.save_history(remaining)
            log_event("WATCHER", f"🔄 {removed_count} entrée(s) d'historique libérée(s) suite à la suppression de '{filename or document_id}'.")
        return removed_count

    async def recover_interrupted_jobs(self) -> Dict[str, Any]:
        """
        Détecte et reprend automatiquement au démarrage du serveur :
        1. Les jobs de conversion/indexation restés au statut 'processing' lors d'un redémarrage ou déploiement.
        2. Les synchronisations SharePoint interrompues au statut 'syncing'.
        """
        now_iso = datetime.datetime.now().isoformat()
        history = self._load_all_history()
        resumed_jobs: List[Tuple[Dict[str, Any], Tuple[str, int, int]]] = []
        missing_files = 0
        history_modified = False

        for item in history:
            if item.get("status") != "processing":
                continue
            item_id = item.get("id")
            if not item_id or item_id in self._active_task_ids:
                continue

            file_path = item.get("file_path") or ""
            if not file_path or not os.path.isfile(file_path):
                item.update({
                    "status": "error",
                    "progress_step": "Erreur (fichier introuvable)",
                    "error_message": "Reprise impossible après redémarrage : fichier source introuvable sur le disque.",
                    "completed_at": now_iso,
                })
                missing_files += 1
                history_modified = True
                continue

            try:
                stat = os.stat(file_path)
                file_key = (os.path.normcase(os.path.normpath(file_path)), int(stat.st_mtime), stat.st_size)
            except Exception as e:
                item.update({
                    "status": "error",
                    "progress_step": "Erreur",
                    "error_message": f"Reprise impossible après redémarrage : {e}",
                    "completed_at": now_iso,
                })
                missing_files += 1
                history_modified = True
                continue

            if file_key in self._active_file_keys:
                continue

            self._cancelled_task_ids.discard(item_id)
            self._active_file_keys.add(file_key)
            self._active_task_ids.add(item_id)
            self._active_item_meta[item_id] = {
                "file_key": file_key,
                "watcher_id": item.get("watcher_id"),
                "collection_id": str(item.get("collection_id") or ""),
                "filename": item.get("filename") or Path(file_path).name,
            }

            item["status"] = "processing"
            item["progress_step"] = "Reprise automatique après redémarrage..."
            item["error_message"] = None
            item["completed_at"] = None
            item["resumed_count"] = int(item.get("resumed_count") or 0) + 1
            item["last_resumed_at"] = now_iso
            history_modified = True
            resumed_jobs.append((item, file_key))

        if history_modified:
            self.save_history(history)

        for item, f_key in resumed_jobs:
            task = asyncio.create_task(self._process_file_worker(item, f_key))
            self._active_tasks[item["id"]] = task

        # Reprise des synchronisations SharePoint interrompues ('syncing')
        watchers = self.get_watchers()
        watchers_modified = False
        resumed_sp_ids: List[str] = []
        for w in watchers:
            if w.get("source_type") != "sharepoint":
                continue
            if w.get("last_sync_status") == "syncing":
                wid = w.get("id")
                if w.get("enabled", True) and wid and wid not in self._sp_syncing_ids:
                    resumed_sp_ids.append(wid)
                else:
                    w["last_sync_status"] = "idle"
                    watchers_modified = True

        if watchers_modified:
            self.save_watchers(watchers)

        for wid in resumed_sp_ids:
            asyncio.create_task(self.sync_sharepoint_watcher(wid))

        summary = {
            "recovered_at": now_iso,
            "resumed_jobs": len(resumed_jobs),
            "missing_files": missing_files,
            "resumed_sharepoint_syncs": len(resumed_sp_ids),
        }
        self._last_recovery_summary = summary

        if resumed_jobs or missing_files or resumed_sp_ids:
            log_event(
                "WATCHER",
                f"♻️ [REPRISE DÉMARRAGE] {len(resumed_jobs)} job(s) d'indexation repris, "
                f"{len(resumed_sp_ids)} synchro(s) SharePoint relancée(s)"
                + (f", {missing_files} fichier(s) source introuvable(s)" if missing_files else "")
                + ".",
            )
        return summary

    async def start_background_listener(self):
        """Démarre la boucle de surveillance périodique en arrière-plan et reprend les jobs interrompus."""
        if self._is_running:
            return
        self._is_shutting_down = False
        self._is_running = True
        try:
            await self.recover_interrupted_jobs()
        except Exception as e:
            log_event("WATCHER", f"⚠️ Erreur lors de la reprise des jobs au démarrage: {e}", level="WARNING")
        self._task = asyncio.create_task(self._listener_loop())
        log_event("WATCHER", "🟢 Service Listener d'écoute automatique des répertoires démarré (Fréquence : 2.5s).")

    async def stop_background_listener(self):
        """Arrête proprement la boucle de surveillance tout en préservant les jobs en cours pour reprise au redémarrage."""
        self._is_shutting_down = True
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

        # Interrompre proprement les workers actifs sans les marquer 'cancelled' afin qu'ils reprennent au redémarrage
        pending_tasks = [t for t in self._active_tasks.values() if t and not t.done()]
        if pending_tasks:
            log_event(
                "WATCHER",
                f"⏸️ [ARRÊT SERVEUR] Mise en pause de {len(pending_tasks)} job(s) en cours pour reprise automatique au redémarrage...",
                level="WARNING",
            )
            for t in pending_tasks:
                t.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(*pending_tasks, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                pass

        log_event("WATCHER", "🔴 Service Listener arrêté.")

    async def _listener_loop(self):
        """Boucle asynchrone continue effectuant un scan local (2.5s) et planifiant les synchros SharePoint périodiques."""
        while self._is_running:
            try:
                await self.scan_all_folders()
                await self._check_scheduled_sharepoint_syncs()
            except Exception as e:
                log_event("WATCHER", f"⚠️ Erreur lors du cycle de surveillance: {e}", level="WARNING")
            
            await asyncio.sleep(2.5)

    async def _check_scheduled_sharepoint_syncs(self):
        """Déclenche les synchronisations SharePoint périodiques dont l'intervalle est échu."""
        watchers = self.get_watchers()
        now = datetime.datetime.now()
        for w in watchers:
            if w.get("source_type") != "sharepoint" or not w.get("enabled", True):
                continue
            wid = w.get("id")
            if not wid or wid in self._sp_syncing_ids:
                continue
            # Ne pas empiler une synchro périodique si des jobs de ce watcher sont encore en cours
            if any(m.get("watcher_id") == wid for m in self._active_item_meta.values()):
                continue
            sp_cfg = w.get("sharepoint_config") or {}
            interval_min = max(1, int(sp_cfg.get("sync_interval_minutes") or 15))
            last_sync_str = w.get("last_sync_at")
            due = False
            if not last_sync_str:
                due = True
            else:
                try:
                    last_dt = datetime.datetime.fromisoformat(last_sync_str)
                    if (now - last_dt).total_seconds() >= interval_min * 60:
                        due = True
                except Exception:
                    due = True
            if due:
                asyncio.create_task(self.sync_sharepoint_watcher(wid))

    def _update_watcher_fields(self, watcher_id: str, updates: Dict[str, Any]):
        watchers = self.get_watchers()
        for w in watchers:
            if w.get("id") == watcher_id:
                w.update(updates)
                break
        self.save_watchers(watchers)

    @staticmethod
    def _sanitize_relative_path(relative_path: str) -> List[str]:
        """Nettoie un chemin relatif SharePoint pour éviter toute traversée de répertoire."""
        parts = []
        for seg in relative_path.replace("\\", "/").split("/"):
            seg = seg.strip()
            if not seg or seg in {".", ".."}:
                continue
            # Remplacer les caractères interdits sur Windows
            safe_seg = "".join("_" if c in '<>:"|?*' else c for c in seg)
            if safe_seg:
                parts.append(safe_seg)
        return parts

    @staticmethod
    def parse_versioned_filename(filename: str) -> Tuple[str, Tuple[int, ...], str]:
        """
        Décompose un nom de fichier versionné en fin de nom en (base_normalisée, tuple_version, extension).
        Exemples :
          'SFD_PROJ1_V29.3.docx'         -> ('sfd_proj1', (29, 3), '.docx')
          'DAG_PROJ1-v1.2.4.pdf'         -> ('dag_proj1', (1, 2, 4), '.pdf')
          'DCT_PROJ1_2.1_final.docx'     -> ('dct_proj1', (2, 1), '.docx')
          'Checklist_v3.xlsx'            -> ('checklist', (3,), '.xlsx')
          'Note_Architecture.docx'       -> ('note_architecture', (), '.docx')
        """
        p = Path(filename or "")
        ext = p.suffix.lower()
        stem = p.stem.strip()

        # Retirer d'éventuels suffixes qualitatifs finaux (_final, _def, _valide, _signed)
        cleaned_stem = re.sub(r"[\s._-]+(?:final|def|definitif|valide|valid[eé]|signed|sign[eé])$", "", stem, flags=re.IGNORECASE)

        # Chercher un suffixe de version en fin de nom :
        # 1) Avec préfixe v/V/ver/version (ex: _V29.3, -v1.2.4, _v3)
        m = re.search(r"[\s._-]+(?:v|ver|version)[\s._-]?(\d+(?:[._]\d+)*)$", cleaned_stem, flags=re.IGNORECASE)
        if not m:
            # 2) Sans préfixe v mais numéro multi-segments en fin de nom (ex: _1.2, -29.3.1)
            m = re.search(r"[\s._-]+(\d+(?:\.\d+)+)$", cleaned_stem)

        if m:
            base = cleaned_stem[:m.start()].strip(" _-.")
            ver_parts = tuple(int(x) for x in re.split(r"[._]", m.group(1)) if x.isdigit())
        else:
            base = cleaned_stem.strip(" _-.")
            ver_parts = ()

        norm_base = re.sub(r"[\s_-]+", "_", (base or stem).lower()).strip("_")
        return norm_base, ver_parts, ext

    @classmethod
    def filter_latest_document_versions(
        cls,
        files: List[Dict[str, Any]],
        max_versions_per_doc: int = 3,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """
        1. Déduplique les fichiers portant exactement le même nom (insensible à la casse) présents dans
           plusieurs répertoires de version (ex: 2027.1 et 2027.2) en ne gardant que le plus récent.
        2. Regroupe par famille de document (nom de base + extension) et conserve uniquement les
           `max_versions_per_doc` versions les plus récentes (ex: 3 dernières versions pour comparatif).
           Si `max_versions_per_doc == 0`, toutes les versions distinctes sont conservées.
        """
        def _pad(t: Tuple[int, ...], width: int = 6) -> Tuple[int, ...]:
            return t + (0,) * max(0, width - len(t))

        def _sort_key(rf: Dict[str, Any]):
            _, f_ver, _ = cls.parse_versioned_filename(rf.get("name", ""))
            vf_tuple = tuple(int(x) for x in (rf.get("version_folder_tuple") or []))
            lm_ts = int(rf.get("last_modified_ts") or 0)
            return (_pad(f_ver), _pad(vf_tuple), lm_ts)

        # Étape 1 : déduplication exacte par nom de fichier normalisé (même version recopiée dans 2027.1 et 2027.2)
        by_exact_name: Dict[str, Dict[str, Any]] = {}
        exact_dups_removed = 0
        for rf in files:
            key = (rf.get("name") or "").strip().lower()
            if not key:
                continue
            if key not in by_exact_name:
                by_exact_name[key] = rf
            else:
                exact_dups_removed += 1
                if _sort_key(rf) > _sort_key(by_exact_name[key]):
                    by_exact_name[key] = rf

        deduped = list(by_exact_name.values())

        # Étape 2 : regrouper par (nom_de_base, ext) et garder les N dernières versions distinctes
        if max_versions_per_doc and max_versions_per_doc > 0:
            groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
            for rf in deduped:
                base, _, ext = cls.parse_versioned_filename(rf.get("name", ""))
                groups.setdefault((base, ext), []).append(rf)

            kept: List[Dict[str, Any]] = []
            older_versions_removed = 0
            for _, group in groups.items():
                group.sort(key=_sort_key, reverse=True)
                kept.extend(group[:max_versions_per_doc])
                if len(group) > max_versions_per_doc:
                    older_versions_removed += len(group) - max_versions_per_doc
        else:
            kept = deduped
            older_versions_removed = 0

        # Trier le résultat final par version de dossier / fichier décroissante
        kept.sort(key=_sort_key, reverse=True)
        return kept, {
            "exact_dups_removed": exact_dups_removed,
            "older_versions_removed": older_versions_removed,
        }

    async def sync_sharepoint_watcher(
        self, watcher_id: str, force_download: bool = False
    ) -> Dict[str, Any]:
        """
        Synchronisation UNIDIRECTIONNELLE EN LECTURE SEULE depuis SharePoint :
        1. Liste les fichiers distants via Microsoft Graph API (GET uniquement)
        2. Télécharge uniquement les fichiers nouveaux/modifiés (ou tous si force_download=True)
        3. Déclenche le scan du watcher pour convertir en .md et indexer dans la collection Albert cible.
        """
        watchers = self.get_watchers()
        watcher = next((w for w in watchers if w.get("id") == watcher_id), None)
        if not watcher:
            raise ValueError(f"Watcher #{watcher_id} introuvable")
        if watcher.get("source_type") != "sharepoint":
            raise ValueError(f"Le watcher #{watcher_id} n'est pas de type SharePoint.")

        if watcher_id in self._sp_syncing_ids:
            return {
                "status": "already_syncing",
                "watcher_id": watcher_id,
                "message": "Une synchronisation SharePoint est déjà en cours pour ce répertoire.",
            }

        self._sp_syncing_ids.add(watcher_id)
        sp_cfg = watcher.get("sharepoint_config") or {}
        site_url = sp_cfg.get("site_url", "")
        drive_name = sp_cfg.get("drive_name", "")
        remote_folder = sp_cfg.get("remote_folder_path", "")
        filter_pattern = watcher.get("filter_pattern") or "*"
        recursive = bool(watcher.get("recursive", True))
        local_dir = watcher.get("folder_path") or os.path.join(settings.SHAREPOINT_SYNC_DIR, watcher_id)
        os.makedirs(local_dir, exist_ok=True)

        self._update_watcher_fields(watcher_id, {
            "last_sync_status": "syncing",
            "last_sync_error": None,
        })

        try:
            creds = sharepoint_client.resolve_credentials(sp_cfg)
            api_mode = creds.get("api_mode", "rest").upper()
            log_event("SHAREPOINT", f"☁️ [SYNC/{api_mode}] Début synchronisation lecture seule '{site_url}' (dossier: '{remote_folder or '/'}') -> '{watcher.get('collection_name')}'...")

            site = await sharepoint_client.resolve_site(creds, site_url)
            drive = await sharepoint_client.resolve_drive(creds, site["id"], drive_name or None)
            site_base_url = site.get("site_base_url") or site.get("web_url")
            log_event("SHAREPOINT", f"📂 [SYNC/{api_mode}] Site '{site['name']}' / Bibliothèque '{drive['name']}' résolus. Parcours de '{remote_folder or '/'}'...")
            min_version_folder = (sp_cfg.get("min_version_folder") or "").strip()
            included_folders = [
                str(x).strip() for x in (sp_cfg.get("included_folders") or []) if str(x).strip()
            ]
            max_versions_per_doc = sp_cfg.get("max_versions_per_doc")
            if max_versions_per_doc is None:
                max_versions_per_doc = 3
            else:
                try:
                    max_versions_per_doc = int(max_versions_per_doc)
                except (ValueError, TypeError):
                    max_versions_per_doc = 3

            remote_files = await sharepoint_client.list_files(
                creds=creds,
                drive_id=drive["id"],
                folder_path=remote_folder,
                recursive=recursive,
                site_base_url=site_base_url,
                min_version_folder=min_version_folder or None,
                included_folders=included_folders or None,
            )

            # Filtrer selon extensions supportées et motif
            matching_files = []
            for rf in remote_files:
                fname = rf.get("name", "")
                if not fname or fname.startswith("~$") or fname.startswith("."):
                    continue
                ext = Path(fname).suffix.lower()
                if ext not in SUPPORTED_EXTENSIONS:
                    continue
                if filter_pattern and filter_pattern != "*":
                    if not (fnmatch.fnmatch(fname.lower(), filter_pattern.lower()) or (filter_pattern.lower() in fname.lower())):
                        continue
                matching_files.append(rf)

            # Dédupliquer inter-répertoires et garder au maximum les N dernières versions de chaque document
            matching_files, filter_stats = self.filter_latest_document_versions(
                matching_files,
                max_versions_per_doc=max_versions_per_doc,
            )
            if filter_stats["exact_dups_removed"] or filter_stats["older_versions_removed"]:
                log_event(
                    "SHAREPOINT",
                    f"🧹 [FILTRE VERSIONS] {len(matching_files)} fichier(s) retenu(s) "
                    f"(doublons inter-répertoires ignorés: {filter_stats['exact_dups_removed']}, "
                    f"anciennes versions > Top {max_versions_per_doc} écartées: {filter_stats['older_versions_removed']})"
                )

            all_state = self._get_sp_sync_state()
            watcher_state = all_state.get(watcher_id, {})

            # Index logique (nom_normalisé, taille) des fichiers déjà synchronisés / indexés (anti-rescan inter-répertoires)
            synced_fingerprints: Dict[Tuple[str, int], Dict[str, Any]] = {}
            for st_item in watcher_state.values():
                if not isinstance(st_item, dict):
                    continue
                st_name = (st_item.get("name") or "").strip().lower()
                st_size = int(st_item.get("size") or 0)
                st_local = st_item.get("local_path") or ""
                if st_name and st_local and os.path.isfile(st_local):
                    synced_fingerprints[(st_name, st_size)] = st_item

            downloaded_count = 0
            skipped_count = 0
            dedup_skipped_count = 0

            interrupted_by_shutdown = False
            for rf in matching_files:
                if self._is_shutting_down:
                    interrupted_by_shutdown = True
                    log_event("SHAREPOINT", f"⏸️ [ARRÊT SERVEUR] Synchronisation SharePoint mise en pause pour #{watcher_id} (reprise automatique au redémarrage).", level="WARNING")
                    break
                if watcher_id in self._cancel_sp_sync_ids:
                    log_event("SHAREPOINT", f"🛑 [ANNULÉ] Synchronisation SharePoint interrompue pour le watcher #{watcher_id}", level="WARNING")
                    break
                item_id = rf["id"]
                rel_parts = self._sanitize_relative_path(rf["relative_path"])
                if not rel_parts:
                    continue
                local_path = os.path.join(local_dir, *rel_parts)

                prev = watcher_state.get(item_id)
                rf_size = int(rf.get("size") or 0)
                rf_mtime = rf.get("last_modified_ts")
                unchanged = (
                    not force_download
                    and prev is not None
                    and os.path.isfile(local_path)
                    and prev.get("etag") == rf.get("etag")
                    and int(prev.get("size") or 0) == rf_size
                    and prev.get("last_modified_ts") == rf_mtime
                )
                if unchanged:
                    skipped_count += 1
                    continue

                # Secours : si le fichier existe déjà localement avec la même taille (et même mtime si connu)
                # suite à une synchro précédente interrompue avant sauvegarde de l'état, éviter de le retélécharger
                if not force_download and os.path.isfile(local_path):
                    try:
                        st_loc = os.stat(local_path)
                        same_size = (rf_size > 0 and st_loc.st_size == rf_size)
                        same_mtime = (rf_mtime is None or abs(int(st_loc.st_mtime) - int(rf_mtime)) <= 2)
                        if same_size and same_mtime:
                            entry = {
                                "name": rf["name"],
                                "relative_path": rf["relative_path"],
                                "local_path": local_path,
                                "app_version": rf.get("version_folder") or self.extract_app_version_from_path(local_path, local_dir),
                                "etag": rf.get("etag") or "",
                                "size": rf_size,
                                "last_modified_ts": rf_mtime,
                                "synced_at": datetime.datetime.now().isoformat(),
                            }
                            watcher_state[item_id] = entry
                            synced_fingerprints[((rf.get("name") or "").strip().lower(), rf_size)] = entry
                            skipped_count += 1
                            continue
                    except Exception:
                        pass

                # Anti-rescan inter-répertoires : même nom de fichier versionné + même taille déjà scanné
                logical_fp = ((rf.get("name") or "").strip().lower(), rf_size)
                if not force_download and logical_fp in synced_fingerprints:
                    dedup_skipped_count += 1
                    skipped_count += 1
                    continue

                log_event("SHAREPOINT", f"⬇️ [TÉLÉCHARGEMENT] '{rf['relative_path']}' ({rf.get('size', 0)} octets)...")
                await sharepoint_client.download_file(
                    creds=creds,
                    drive_id=drive["id"],
                    item_id=item_id,
                    destination_path=local_path,
                    download_url=rf.get("download_url") or None,
                    mtime_ts=rf_mtime,
                    site_base_url=site_base_url,
                    server_relative_url=rf.get("server_relative_url"),
                )
                entry = {
                    "name": rf["name"],
                    "relative_path": rf["relative_path"],
                    "local_path": local_path,
                    "app_version": rf.get("version_folder") or self.extract_app_version_from_path(local_path, local_dir),
                    "etag": rf.get("etag") or "",
                    "size": rf_size,
                    "last_modified_ts": rf_mtime,
                    "synced_at": datetime.datetime.now().isoformat(),
                }
                watcher_state[item_id] = entry
                synced_fingerprints[logical_fp] = entry
                downloaded_count += 1
                # Sauvegarde incrémentale pour ne pas retélécharger ce fichier si la synchro est interrompue
                all_state[watcher_id] = watcher_state
                self._save_sp_sync_state(all_state)

            all_state[watcher_id] = watcher_state
            self._save_sp_sync_state(all_state)

            if interrupted_by_shutdown or self._is_shutting_down:
                # Garder last_sync_status='syncing' pour relancer automatiquement la synchro au redémarrage
                return {
                    "status": "paused_for_restart",
                    "watcher_id": watcher_id,
                    "downloaded_count": downloaded_count,
                }

            now_iso = datetime.datetime.now().isoformat()
            self._update_watcher_fields(watcher_id, {
                "last_sync_at": now_iso,
                "last_sync_status": "ok",
                "last_sync_error": None,
                "last_sync_downloaded": downloaded_count,
                "last_sync_remote_count": len(matching_files),
            })

            # Lancer immédiatement la conversion .md + indexation dans Albert API (sauf si annulé)
            if watcher_id in self._cancel_sp_sync_ids:
                ingested = 0
            else:
                ingested = await self.scan_all_folders(
                    force_reprocess=force_download,
                    target_watcher_id=watcher_id,
                )

            log_event(
                "SHAREPOINT",
                f"✅ [SYNC TERMINÉE] '{site['name']}' / '{remote_folder or '/'}' : "
                f"{downloaded_count} téléchargé(s), {skipped_count} inchangé(s), {ingested} mis en indexation."
            )
            return {
                "status": "success",
                "watcher_id": watcher_id,
                "site_name": site["name"],
                "drive_name": drive["name"],
                "remote_files_count": len(matching_files),
                "downloaded_count": downloaded_count,
                "skipped_count": skipped_count,
                "ingested_count": ingested,
            }
        except asyncio.CancelledError:
            if self._is_shutting_down:
                log_event("SHAREPOINT", f"⏸️ [ARRÊT SERVEUR] Synchronisation SharePoint #{watcher_id} interrompue — reprise automatique au redémarrage.", level="WARNING")
                return {"status": "paused_for_restart", "watcher_id": watcher_id}
            self._update_watcher_fields(watcher_id, {
                "last_sync_status": "idle",
                "last_sync_error": None,
            })
            return {"status": "cancelled", "watcher_id": watcher_id}
        except Exception as e:
            err_msg = str(e).strip() or f"{type(e).__name__}: {repr(e)}"
            log_event("SHAREPOINT", f"❌ [SYNC ERREUR] Watcher #{watcher_id} ('{site_url}'): {err_msg}", level="ERROR")
            self._update_watcher_fields(watcher_id, {
                "last_sync_at": datetime.datetime.now().isoformat(),
                "last_sync_status": "error",
                "last_sync_error": err_msg,
            })
            return {
                "status": "error",
                "watcher_id": watcher_id,
                "error": err_msg,
            }
        finally:
            self._sp_syncing_ids.discard(watcher_id)
            self._cancel_sp_sync_ids.discard(watcher_id)

    async def sync_all_sharepoint_watchers(
        self,
        force_download: bool = False,
        target_watcher_id: Optional[str] = None,
        target_collection_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Déclenche la synchronisation SharePoint pour tous les watchers SharePoint ciblés."""
        watchers = self.get_watchers()
        targets = []
        for w in watchers:
            if w.get("source_type") != "sharepoint":
                continue
            if target_watcher_id:
                if w.get("id") == target_watcher_id:
                    targets.append(w)
            elif target_collection_id:
                if str(w.get("collection_id")) == str(target_collection_id) or str(w.get("collection_name")) == str(target_collection_id):
                    targets.append(w)
            elif w.get("enabled", True):
                targets.append(w)

        results = []
        for w in targets:
            res = await self.sync_sharepoint_watcher(w["id"], force_download=force_download)
            results.append(res)
        return results

    async def scan_all_folders(
        self,
        force_reprocess: bool = False,
        target_watcher_id: Optional[str] = None,
        target_collection_id: Optional[str] = None
    ) -> int:
        """
        Parcourt les répertoires surveillés, détecte les documents et lance leur conversion + indexation.
        - Si force_reprocess=True : ignore le statut 'completed' dans l'historique et régénère / ré-indexe
          tous les fichiers du répertoire (ou de la collection ciblée).
        """
        async with self._scan_lock:
            watchers = self.get_watchers()
            if target_watcher_id:
                active_watchers = [w for w in watchers if w.get("id") == target_watcher_id]
            elif target_collection_id:
                active_watchers = [
                    w for w in watchers
                    if str(w.get("collection_id")) == str(target_collection_id)
                    or str(w.get("collection_name")) == str(target_collection_id)
                ]
            else:
                active_watchers = [w for w in watchers if w.get("enabled", True)]

            if not active_watchers:
                return 0

            history = self._load_all_history()
            
            # Indexer les fichiers déjà connus : l'historique est trié du plus récent au plus ancien,
            # donc ne jamais écraser un statut plus récent par une ancienne entrée
            known_files = {}
            known_by_normpath = {}
            for h in history:
                npath = os.path.normcase(os.path.normpath(h.get("file_path", "")))
                key = (npath, h.get("file_mtime"), h.get("file_size"))
                if key not in known_files:
                    known_files[key] = h.get("status")
                if npath not in known_by_normpath:
                    known_by_normpath[npath] = h

            new_detected_items = []
            now_str = datetime.datetime.now().isoformat()

            for watcher in active_watchers:
                folder_path = watcher.get("folder_path")
                if not folder_path or not os.path.exists(folder_path):
                    continue

                filter_pattern = watcher.get("filter_pattern") or "*"
                recursive = watcher.get("recursive", False)
                collection_id = str(watcher.get("collection_id"))
                collection_name = watcher.get("collection_name") or f"Collection {collection_id}"
                watcher_id = watcher.get("id")

                watcher["last_scan_at"] = now_str

                path_obj = Path(folder_path)
                try:
                    file_iterator = list(path_obj.rglob("*") if recursive else path_obj.glob("*"))
                except Exception as e:
                    log_event("WATCHER", f"⚠️ Erreur parcours dossier '{folder_path}': {e}", level="WARNING")
                    continue

                for f in file_iterator:
                    if not f.is_file():
                        continue

                    # Ignorer les fichiers temporaires Word / lock ou fichiers .tmp
                    if f.name.startswith("~$") or f.name.startswith(".") or f.suffix.lower() == ".tmp":
                        continue

                    if f.suffix.lower() not in SUPPORTED_EXTENSIONS:
                        continue

                    # Vérifier le filtre par nom (glob ou sous-chaîne)
                    name = f.name
                    if not (fnmatch.fnmatch(name.lower(), filter_pattern.lower()) or (filter_pattern.lower() in name.lower())):
                        continue

                    try:
                        stat = f.stat()
                        file_mtime = int(stat.st_mtime)
                        file_size = stat.st_size
                        resolved_path = str(f.resolve())
                        norm_path = os.path.normcase(os.path.normpath(resolved_path))
                    except Exception:
                        continue

                    file_key = (norm_path, file_mtime, file_size)

                    # Si déjà activement en cours de traitement
                    if file_key in self._active_file_keys:
                        continue

                    # En mode normal (non forcé), ignorer les fichiers déjà traités, en cours, annulés ou en erreur
                    # (les fichiers en erreur se relancent manuellement ou si le fichier change sur disque)
                    if not force_reprocess:
                        if file_key in known_files and known_files[file_key] in ["completed", "processing", "cancelled", "error"]:
                            continue

                    app_version = self.extract_app_version_from_path(resolved_path, folder_path)
                    existing_item = known_by_normpath.get(norm_path)
                    if force_reprocess and existing_item:
                        item_id = existing_item["id"]
                        old_doc_id = existing_item.get("albert_document_id")
                        existing_item.update({
                            "watcher_id": watcher_id,
                            "collection_id": str(collection_id),
                            "collection_name": collection_name,
                            "file_path": resolved_path,
                            "filename": f.name,
                            "app_version": app_version or existing_item.get("app_version", ""),
                            "file_size": file_size,
                            "file_mtime": file_mtime,
                            "status": "processing",
                            "progress_step": "Régénération & Ré-indexation...",
                            "error_message": None,
                            "old_albert_document_id": old_doc_id,
                            "started_at": now_str,
                            "completed_at": None
                        })
                        self._cancelled_task_ids.discard(item_id)
                        self._active_file_keys.add(file_key)
                        self._active_task_ids.add(item_id)
                        self._active_item_meta[item_id] = {
                            "file_key": file_key,
                            "watcher_id": watcher_id,
                            "collection_id": str(collection_id),
                            "filename": f.name,
                        }
                        new_detected_items.append((existing_item, file_key, False))
                    else:
                        item_id = f"item_{str(uuid.uuid4())[:8]}"
                        self._cancelled_task_ids.discard(item_id)
                        self._active_file_keys.add(file_key)
                        self._active_task_ids.add(item_id)
                        self._active_item_meta[item_id] = {
                            "file_key": file_key,
                            "watcher_id": watcher_id,
                            "collection_id": str(collection_id),
                            "filename": f.name,
                        }

                        history_item = {
                            "id": item_id,
                            "watcher_id": watcher_id,
                            "collection_id": str(collection_id),
                            "collection_name": collection_name,
                            "file_path": resolved_path,
                            "filename": f.name,
                            "app_version": app_version,
                            "file_size": file_size,
                            "file_mtime": file_mtime,
                            "status": "processing",
                            "progress_step": "En file d'attente...",
                            "error_message": None,
                            "albert_document_id": None,
                            "markdown_file": None,
                            "detected_at": now_str,
                            "started_at": now_str,
                            "completed_at": None,
                            "char_count": 0,
                            "pages_count": 1,
                            "tables_count": 0
                        }
                        new_detected_items.append((history_item, file_key, True))

            if new_detected_items:
                for item, _, is_new in new_detected_items:
                    if is_new:
                        history.insert(0, item)
                    log_event("WATCHER", f"⚡ [{'REGÉNÉRATION' if force_reprocess else 'DÉTECTÉ'}] Fichier '{item['filename']}' -> Mis en traitement pour '{item['collection_name']}'.")
                
                self.save_history(history)
                self.save_watchers(watchers)

                for item, f_key, _ in new_detected_items:
                    task = asyncio.create_task(self._process_file_worker(item, f_key))
                    self._active_tasks[item["id"]] = task

            return len(new_detected_items)

    async def _process_file_worker(self, history_item: Dict[str, Any], file_key: Tuple[str, int, int]):
        """Worker asynchrone qui exécute la conversion et l'indexation avec gestion de concurrence."""
        item_id = history_item["id"]
        filename = history_item["filename"]
        file_path = history_item["file_path"]
        collection_id = history_item["collection_id"]
        collection_name = history_item["collection_name"]
        app_version = history_item.get("app_version") or self.extract_app_version_from_path(file_path)
        old_doc_id = history_item.get("old_albert_document_id") or history_item.get("albert_document_id")
        t_start = time.time()

        try:
            if item_id in self._cancelled_task_ids:
                raise asyncio.CancelledError()

            async with self._semaphore:
                if item_id in self._cancelled_task_ids:
                    raise asyncio.CancelledError()

                history_item["progress_step"] = "Conversion Markdown & Analyse LLM..."
                if app_version:
                    history_item["app_version"] = app_version
                self._update_history_item(item_id, history_item)
                log_event("WATCHER", f"🔄 [CONVERSION] Traitement de '{filename}' pour '{collection_name}' (ID: {collection_id})...")

                # Étape 1 : Conversion en Markdown (.md) avec stockage hiérarchisé des images et analyse UML
                conv_result = await DocumentConverter.convert_to_markdown(
                    file_path=file_path,
                    filename=filename,
                    collection_name=collection_name,
                    app_version=app_version
                )

                if item_id in self._cancelled_task_ids:
                    raise asyncio.CancelledError()

                # Si c'est une régénération d'un document déjà indexé, supprimer l'ancien document dans Albert API pour éviter les doublons
                if old_doc_id and str(old_doc_id) != "OK":
                    try:
                        await albert_client.delete_document(str(old_doc_id))
                    except Exception:
                        pass

                history_item["progress_step"] = "Indexation Albert API..."
                self._update_history_item(item_id, history_item)

                md_content = conv_result["markdown_content"]
                temp_id = str(uuid.uuid4())[:8]
                md_filename = f"{temp_id}_{Path(filename).stem}.md"
                converted_md_path = os.path.join(settings.CONVERTED_DIR, md_filename)

                os.makedirs(settings.CONVERTED_DIR, exist_ok=True)
                with open(converted_md_path, "w", encoding="utf-8") as f_md:
                    f_md.write(md_content)

                # Étape 2 : Envoi vers l'API Albert
                log_event("WATCHER", f"📤 [INDEXATION] Envoi de '{md_filename}' vers Albert API (Collection: {collection_id})...")
                ingest_result = await albert_client.upload_document(
                    collection_id=collection_id,
                    file_path=converted_md_path,
                    filename=f"{Path(filename).stem}.md"
                )

                albert_doc_id = str(ingest_result.get("id") or ingest_result.get("document_id") or "OK")

                # Étape 3 : Mise à jour des métadonnées locales documents_meta.json (en remplaçant l'ancienne entrée si existante)
                try:
                    docs_meta_file = os.path.join(settings.CONVERTED_DIR, "documents_meta.json")
                    docs = []
                    if os.path.exists(docs_meta_file):
                        with open(docs_meta_file, "r", encoding="utf-8") as f:
                            docs = json.load(f)
                    
                    # Nettoyer l'ancienne entrée du même fichier dans cette collection
                    docs = [
                        d for d in docs
                        if not (
                            (old_doc_id and str(d.get("id")) == str(old_doc_id))
                            or (str(d.get("collection_id")) == str(collection_id) and d.get("name") == filename)
                        )
                    ]

                    watcher_source = "auto_watcher"
                    try:
                        w_list = self.get_watchers()
                        w_match = next((w for w in w_list if w.get("id") == history_item.get("watcher_id")), None)
                        if w_match and w_match.get("source_type") == "sharepoint":
                            watcher_source = "sharepoint_sync"
                    except Exception:
                        pass

                    new_doc_entry = {
                        "id": albert_doc_id,
                        "filename": md_filename,
                        "name": filename,
                        "doc_title": conv_result.get("doc_title", Path(filename).stem),
                        "doc_version": conv_result.get("doc_version", "N/A"),
                        "app_version": app_version or "",
                        "collection_id": collection_id,
                        "original_format": Path(filename).suffix.lower(),
                        "size_chars": conv_result["char_count"],
                        "chunk_size": 2048,
                        "chunk_overlap": 256,
                        "status": "indexed_in_albert",
                        "ingested_at": datetime.datetime.now().isoformat(),
                        "source": watcher_source
                    }
                    docs.append(new_doc_entry)
                    with open(docs_meta_file, "w", encoding="utf-8") as f:
                        json.dump(docs, f, indent=2, ensure_ascii=False)
                except Exception as meta_err:
                    log_event("WATCHER", f"⚠️ Erreur mise à jour documents_meta.json: {meta_err}", level="WARNING")

                # Étape 4 : Finalisation statut 'completed'
                completed_time = datetime.datetime.now().isoformat()
                elapsed_sec = round(time.time() - t_start, 1)
                history_item.pop("old_albert_document_id", None)
                history_item.update({
                    "status": "completed",
                    "progress_step": "Terminé",
                    "albert_document_id": albert_doc_id,
                    "markdown_file": md_filename,
                    "completed_at": completed_time,
                    "processing_time_sec": elapsed_sec,
                    "char_count": conv_result["char_count"],
                    "pages_count": conv_result.get("pages_count", 1),
                    "tables_count": conv_result.get("tables_count", 0)
                })
                self._update_history_item(item_id, history_item)

                # Incrémenter les stats du watcher
                watchers = self.get_watchers()
                for w in watchers:
                    if w.get("id") == history_item.get("watcher_id"):
                        w["total_processed"] = w.get("total_processed", 0) + 1
                        break
                self.save_watchers(watchers)

                log_event("WATCHER", f"✅ [TRAITÉ] Document '{filename}' converti et indexé avec succès dans Albert API (Doc #{albert_doc_id} en {elapsed_sec}s)")

        except asyncio.CancelledError:
            if self._is_shutting_down and item_id not in self._cancelled_task_ids:
                log_event("WATCHER", f"⏸️ [ARRÊT SERVEUR] Traitement interrompu pour '{filename}' (item {item_id}) — reprise automatique prévue au redémarrage.", level="WARNING")
                history_item.update({
                    "status": "processing",
                    "progress_step": "Interrompu (redémarrage serveur) — reprise prévue...",
                    "error_message": None,
                    "completed_at": None,
                })
                self._update_history_item(item_id, history_item)
            else:
                log_event("WATCHER", f"🛑 [ANNULÉ] Traitement annulé pour '{filename}' (item {item_id})", level="WARNING")
                history_item.update({
                    "status": "cancelled",
                    "progress_step": "Annulé",
                    "error_message": None,
                    "completed_at": datetime.datetime.now().isoformat()
                })
                self._update_history_item(item_id, history_item)

        except Exception as e:
            err_msg = str(e)
            log_event("WATCHER", f"❌ [ERREUR] Échec du traitement de '{filename}': {err_msg}", level="ERROR")
            history_item.update({
                "status": "error",
                "progress_step": "Erreur",
                "error_message": err_msg,
                "completed_at": datetime.datetime.now().isoformat()
            })
            self._update_history_item(item_id, history_item)

        finally:
            # Libérer la clé de tracking pour permettre une éventuelle relance future
            if file_key in self._active_file_keys:
                self._active_file_keys.discard(file_key)
            if item_id in self._active_task_ids:
                self._active_task_ids.discard(item_id)
            self._active_tasks.pop(item_id, None)
            self._active_item_meta.pop(item_id, None)
            self._cancelled_task_ids.discard(item_id)

    def cancel_history_item(self, item_id: str) -> Dict[str, Any]:
        """Annule une indexation en cours pour un document spécifique."""
        history = self.get_history(limit=2000)
        target = next((h for h in history if h.get("id") == item_id), None)
        if not target:
            return {"cancelled": False, "reason": "Élément introuvable"}

        self._cancelled_task_ids.add(item_id)
        task = self._active_tasks.get(item_id)
        if task and not task.done():
            task.cancel()

        meta = self._active_item_meta.pop(item_id, None)
        if meta and meta.get("file_key") in self._active_file_keys:
            self._active_file_keys.discard(meta["file_key"])
        self._active_task_ids.discard(item_id)

        if target.get("status") == "processing" or (task and not task.done()):
            target.update({
                "status": "cancelled",
                "progress_step": "Annulé",
                "error_message": None,
                "completed_at": datetime.datetime.now().isoformat(),
            })
            self.save_history(history)
            log_event("WATCHER", f"🛑 [ANNULATION UNITAIRE] Indexation annulée pour '{target.get('filename')}'", level="WARNING")
            return {"cancelled": True, "item_id": item_id, "filename": target.get("filename")}

        return {"cancelled": False, "reason": f"Le document n'est pas en cours d'indexation (statut: {target.get('status')})"}

    def cancel_all_processing(
        self,
        watcher_id: Optional[str] = None,
        collection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Annule massivement toutes les indexations en cours (et synchronisations SharePoint actives)."""
        # 1. Signaler l'arrêt aux synchronisations SharePoint en cours
        for sp_wid in list(self._sp_syncing_ids):
            if watcher_id and sp_wid != watcher_id:
                continue
            self._cancel_sp_sync_ids.add(sp_wid)

        # 2. Annuler toutes les tâches asyncio actives correspondantes
        cancelled_ids: Set[str] = set()
        for item_id, task in list(self._active_tasks.items()):
            meta = self._active_item_meta.get(item_id, {})
            if watcher_id and meta.get("watcher_id") != watcher_id:
                continue
            if collection_id and str(meta.get("collection_id")) != str(collection_id):
                continue
            self._cancelled_task_ids.add(item_id)
            if task and not task.done():
                task.cancel()
            cancelled_ids.add(item_id)
            if meta.get("file_key") in self._active_file_keys:
                self._active_file_keys.discard(meta["file_key"])
            self._active_task_ids.discard(item_id)

        # 3. Marquer immédiatement tous les éléments 'processing' correspondants comme 'cancelled'
        history = self.get_history(limit=2000)
        now_iso = datetime.datetime.now().isoformat()
        updated_count = 0
        for h in history:
            if h.get("status") != "processing" and h.get("id") not in cancelled_ids:
                continue
            if watcher_id and h.get("watcher_id") != watcher_id:
                continue
            if collection_id and str(h.get("collection_id")) != str(collection_id):
                continue
            h.update({
                "status": "cancelled",
                "progress_step": "Annulé",
                "error_message": None,
                "completed_at": now_iso,
            })
            updated_count += 1

        if updated_count > 0:
            self.save_history(history)

        log_event(
            "WATCHER",
            f"🛑 [ANNULATION MASSIVE] {updated_count} indexation(s) en cours annulée(s).",
            level="WARNING",
        )
        return {
            "status": "success",
            "cancelled_count": updated_count,
            "message": f"{updated_count} indexation(s) en cours annulée(s).",
        }

    async def retry_history_item(self, item_id: str) -> bool:
        """Relance manuellement la conversion (.md) et l'indexation d'un fichier (en erreur, annulé ou déjà traité)."""
        history = self.get_history(limit=2000)
        target = None
        for h in history:
            if h.get("id") == item_id:
                target = h
                break
        if not target:
            return False

        file_path = target.get("file_path")
        if not file_path or not os.path.exists(file_path):
            target["status"] = "error"
            target["error_message"] = "Le fichier physique source n'existe plus sur le disque."
            self._update_history_item(item_id, target)
            return False

        self._cancelled_task_ids.discard(item_id)
        target["old_albert_document_id"] = target.get("albert_document_id")
        target["status"] = "processing"
        target["progress_step"] = "Régénération & Ré-indexation..."
        target["error_message"] = None
        target["started_at"] = datetime.datetime.now().isoformat()
        target["completed_at"] = None
        self._update_history_item(item_id, target)

        stat = os.stat(file_path)
        file_key = (os.path.normcase(os.path.normpath(file_path)), int(stat.st_mtime), stat.st_size)
        self._active_file_keys.add(file_key)
        self._active_task_ids.add(item_id)
        self._active_item_meta[item_id] = {
            "file_key": file_key,
            "watcher_id": target.get("watcher_id"),
            "collection_id": str(target.get("collection_id")),
            "filename": target.get("filename"),
        }

        # Relancer en tâche d'arrière-plan
        task = asyncio.create_task(self._process_file_worker(target, file_key))
        self._active_tasks[item_id] = task
        return True

# Instance singleton du WatcherService
watcher_service = WatcherService()
