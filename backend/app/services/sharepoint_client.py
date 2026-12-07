import os
import re
import json
import time
import uuid
import base64
import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import urlparse, quote

import httpx
import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography import x509

from app.core.config import settings
from app.core.logger import log_event

SHAREPOINT_CONFIG_FILE = os.path.join(settings.STORAGE_DIR, "sharepoint_config.json")
GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"


class SharePointAuthError(Exception):
    """Erreur d'authentification Entra ID / certificat pour SharePoint."""


class SharePointAPIError(Exception):
    """Erreur lors d'un appel Microsoft Graph API (lecture seule SharePoint)."""


class SharePointClient:
    """
    Client Microsoft Graph API strictement en LECTURE SEULE (GET uniquement vers Graph/SharePoint)
    utilisant l'authentification applicative Entra ID par certificat :
    - tenant_id
    - client_id
    - cert_thumbprint (SHA-1 hex)
    - cert_path (.pem / .key / .pfx / .p12)
    - cert_password (optionnel si la clé privée ou le PFX est chiffré)
    """

    def __init__(self):
        # Cache des tokens OAuth2 indexé par (tenant_id, client_id, thumbprint, cert_path)
        self._token_cache: Dict[Tuple[str, str, str, str], Tuple[str, float]] = {}

    # =========================================================================
    # GESTION DE LA CONFIGURATION GLOBALE SHAREPOINT
    # =========================================================================

    def get_saved_global_config(self) -> Dict[str, Any]:
        """Lit la configuration SharePoint globale persistée dans storage/sharepoint_config.json."""
        if not os.path.exists(SHAREPOINT_CONFIG_FILE):
            return {}
        try:
            with open(SHAREPOINT_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as e:
            log_event("SHAREPOINT", f"⚠️ Erreur lecture sharepoint_config.json: {e}", level="WARNING")
            return {}

    def save_global_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """Persiste la configuration globale SharePoint (sans écraser le mot de passe s'il est masqué)."""
        os.makedirs(settings.STORAGE_DIR, exist_ok=True)
        existing = self.get_saved_global_config()

        new_cfg = {
            "tenant_id": (config.get("tenant_id") or "").strip(),
            "client_id": (config.get("client_id") or "").strip(),
            "cert_thumbprint": existing.get("cert_thumbprint", ""),
            "cert_path": (config.get("cert_path") or "").strip(),
            "cert_password": existing.get("cert_password", ""),
        }

        if "cert_thumbprint" in config and config["cert_thumbprint"] is not None:
            raw_thumb = str(config["cert_thumbprint"]).strip()
            if raw_thumb != "********":
                new_cfg["cert_thumbprint"] = self.normalize_thumbprint(raw_thumb)

        if "cert_password" in config and config["cert_password"] is not None:
            pwd = str(config["cert_password"])
            if pwd != "********":
                new_cfg["cert_password"] = pwd

        with open(SHAREPOINT_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(new_cfg, f, indent=2, ensure_ascii=False)

        # Invalider le cache des tokens après changement de config
        self._token_cache.clear()
        log_event("SHAREPOINT", "🔧 Configuration globale SharePoint (certificat Entra ID) mise à jour.")
        return self.get_public_global_config()

    def get_effective_global_config(self) -> Dict[str, str]:
        """Fusionne la config persistée (prioritaire) avec les variables d'environnement (.env)."""
        saved = self.get_saved_global_config()
        return {
            "tenant_id": (saved.get("tenant_id") or settings.SHAREPOINT_TENANT_ID or "").strip(),
            "client_id": (saved.get("client_id") or settings.SHAREPOINT_CLIENT_ID or "").strip(),
            "cert_thumbprint": self.normalize_thumbprint(
                saved.get("cert_thumbprint") or settings.SHAREPOINT_CERT_THUMBPRINT or ""
            ),
            "cert_path": (saved.get("cert_path") or settings.SHAREPOINT_CERT_PATH or "").strip(),
            "cert_password": saved.get("cert_password") or settings.SHAREPOINT_CERT_PASSWORD or "",
        }

    def get_public_global_config(self) -> Dict[str, Any]:
        """Retourne la configuration globale sans exposer l'empreinte ni le mot de passe en clair."""
        eff = self.get_effective_global_config()
        cert_exists = bool(eff["cert_path"] and os.path.isfile(eff["cert_path"]))
        configured = bool(eff["tenant_id"] and eff["client_id"] and eff["cert_path"])
        return {
            "tenant_id": eff["tenant_id"],
            "client_id": eff["client_id"],
            "has_cert_thumbprint": bool(eff["cert_thumbprint"]),
            "cert_path": eff["cert_path"],
            "has_cert_password": bool(eff["cert_password"]),
            "cert_file_exists": cert_exists,
            "configured": configured,
        }

    def resolve_credentials(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        """Résout les identifiants effectifs : overrides du watcher > config globale UI > .env."""
        base = self.get_effective_global_config()
        if not overrides:
            return base
        override_thumb = (overrides.get("cert_thumbprint") or "").strip()
        effective_thumb = (
            self.normalize_thumbprint(override_thumb)
            if override_thumb and override_thumb != "********"
            else base["cert_thumbprint"]
        )
        return {
            "tenant_id": (overrides.get("tenant_id") or base["tenant_id"]).strip(),
            "client_id": (overrides.get("client_id") or base["client_id"]).strip(),
            "cert_thumbprint": effective_thumb,
            "cert_path": (overrides.get("cert_path") or base["cert_path"]).strip(),
            "cert_password": (
                overrides["cert_password"]
                if overrides.get("cert_password") and overrides.get("cert_password") != "********"
                else base["cert_password"]
            ),
        }

    # =========================================================================
    # AUTHENTIFICATION ENTRA ID PAR CERTIFICAT (CLIENT ASSERTION JWT RS256)
    # =========================================================================

    @staticmethod
    def normalize_thumbprint(thumbprint: str) -> str:
        """Nettoie une empreinte SHA-1 (supprime espaces, ':', '-', préfixe 0x)."""
        if not thumbprint:
            return ""
        cleaned = re.sub(r"[\s:\-]", "", thumbprint.strip())
        if cleaned.lower().startswith("0x"):
            cleaned = cleaned[2:]
        return cleaned.upper()

    def _load_private_key_and_thumbprint(
        self, cert_path: str, cert_thumbprint: str = "", cert_password: str = ""
    ) -> Tuple[Any, str]:
        """
        Charge la clé privée depuis un fichier .pem/.key ou .pfx/.p12 et valide/calcule
        l'empreinte SHA-1 (thumbprint) pour l'en-tête JWT `x5t`.
        """
        if not cert_path:
            raise SharePointAuthError("Le chemin du certificat (cert_path) est obligatoire.")
        if not os.path.isfile(cert_path):
            raise SharePointAuthError(f"Fichier certificat introuvable : '{cert_path}'")

        with open(cert_path, "rb") as f:
            raw_bytes = f.read()

        pwd_bytes = cert_password.encode("utf-8") if cert_password else None
        ext = Path(cert_path).suffix.lower()
        private_key = None
        cert_obj = None

        # 1. Fichier PKCS#12 (.pfx / .p12)
        if ext in {".pfx", ".p12"} or not raw_bytes.lstrip().startswith(b"-----BEGIN"):
            try:
                private_key, cert_obj, _ = pkcs12.load_key_and_certificates(raw_bytes, pwd_bytes)
            except Exception as pfx_err:
                if ext in {".pfx", ".p12"}:
                    raise SharePointAuthError(
                        f"Impossible de charger le certificat PFX/P12 '{cert_path}' : {pfx_err}"
                    ) from pfx_err

        # 2. Fichier PEM (.pem / .key / .crt)
        if private_key is None:
            try:
                private_key = serialization.load_pem_private_key(raw_bytes, password=pwd_bytes)
            except Exception as pem_err:
                raise SharePointAuthError(
                    f"Impossible de charger la clé privée PEM '{cert_path}' : {pem_err}"
                ) from pem_err

            # Tenter aussi d'extraire le certificat X.509 s'il est présent dans le même PEM
            if b"-----BEGIN CERTIFICATE-----" in raw_bytes:
                try:
                    cert_obj = x509.load_pem_x509_certificate(raw_bytes)
                except Exception:
                    cert_obj = None

        if private_key is None:
            raise SharePointAuthError(f"Aucune clé privée valide trouvée dans '{cert_path}'.")

        clean_thumb = self.normalize_thumbprint(cert_thumbprint)
        if not clean_thumb and cert_obj is not None:
            clean_thumb = cert_obj.fingerprint(hashes.SHA1()).hex().upper()

        if not clean_thumb:
            raise SharePointAuthError(
                "L'empreinte du certificat (cert_thumbprint) est obligatoire lorsqu'elle ne peut pas être extraite du fichier."
            )

        try:
            bytes.fromhex(clean_thumb)
        except ValueError as hex_err:
            raise SharePointAuthError(
                f"Format de cert_thumbprint invalide (hexadécimal attendu) : '{cert_thumbprint}'"
            ) from hex_err

        return private_key, clean_thumb

    def _build_client_assertion(self, creds: Dict[str, str]) -> str:
        """Construit le JWT client_assertion RS256 signé avec la clé privée du certificat."""
        tenant_id = creds.get("tenant_id", "").strip()
        client_id = creds.get("client_id", "").strip()
        cert_path = creds.get("cert_path", "").strip()
        cert_thumbprint = creds.get("cert_thumbprint", "").strip()
        cert_password = creds.get("cert_password", "")

        if not tenant_id:
            raise SharePointAuthError("tenant_id est obligatoire.")
        if not client_id:
            raise SharePointAuthError("client_id est obligatoire.")

        private_key, clean_thumb = self._load_private_key_and_thumbprint(
            cert_path=cert_path,
            cert_thumbprint=cert_thumbprint,
            cert_password=cert_password,
        )

        x5t = base64.urlsafe_b64encode(bytes.fromhex(clean_thumb)).rstrip(b"=").decode("ascii")
        now = int(time.time())
        token_endpoint = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"

        payload = {
            "aud": token_endpoint,
            "iss": client_id,
            "sub": client_id,
            "jti": str(uuid.uuid4()),
            "nbf": now - 30,
            "iat": now,
            "exp": now + 600,
        }
        headers = {
            "alg": "RS256",
            "typ": "JWT",
            "x5t": x5t,
        }

        return jwt.encode(payload, private_key, algorithm="RS256", headers=headers)

    async def get_access_token(self, creds: Dict[str, str], force_refresh: bool = False) -> str:
        """Obtient (ou récupère depuis le cache) un access token Microsoft Graph (client_credentials)."""
        cache_key = (
            creds.get("tenant_id", ""),
            creds.get("client_id", ""),
            self.normalize_thumbprint(creds.get("cert_thumbprint", "")),
            creds.get("cert_path", ""),
        )
        now = time.time()
        if not force_refresh and cache_key in self._token_cache:
            token, expires_at = self._token_cache[cache_key]
            if expires_at > now + 120:
                return token

        assertion = self._build_client_assertion(creds)
        tenant_id = creds["tenant_id"].strip()
        client_id = creds["client_id"].strip()
        token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"

        form_data = {
            "client_id": client_id,
            "scope": "https://graph.microsoft.com/.default",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
            "grant_type": "client_credentials",
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(token_url, data=form_data)
        except Exception as net_err:
            raise SharePointAuthError(f"Erreur réseau lors de l'authentification Entra ID : {net_err}") from net_err

        if resp.status_code != 200:
            try:
                err_json = resp.json()
                err_desc = err_json.get("error_description") or err_json.get("error") or resp.text
            except Exception:
                err_desc = resp.text
            raise SharePointAuthError(f"Échec authentification Entra ID ({resp.status_code}) : {err_desc}")

        data = resp.json()
        access_token = data.get("access_token")
        if not access_token:
            raise SharePointAuthError("Aucun access_token retourné par Microsoft Entra ID.")

        expires_in = int(data.get("expires_in", 3599))
        self._token_cache[cache_key] = (access_token, now + expires_in)
        return access_token

    async def _graph_get(self, creds: Dict[str, str], url: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Exécute uniquement une requête HTTP GET vers Microsoft Graph (garantie lecture seule)."""
        token = await self.get_access_token(creds)
        full_url = url if url.startswith("http") else f"{GRAPH_BASE_URL}{url}"

        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(
                full_url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                params=params,
            )

        if resp.status_code == 401:
            # Rafraîchir le token une fois en cas d'expiration
            token = await self.get_access_token(creds, force_refresh=True)
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.get(
                    full_url,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    params=params,
                )

        if resp.status_code >= 400:
            try:
                err_body = resp.json()
                msg = err_body.get("error", {}).get("message") or resp.text
            except Exception:
                msg = resp.text
            raise SharePointAPIError(f"Erreur Graph API ({resp.status_code}) : {msg}")

        return resp.json()

    # =========================================================================
    # OPÉRATIONS SHAREPOINT (LECTURE SEULE UNIQUEMENT)
    # =========================================================================

    @staticmethod
    def parse_site_url(site_url: str) -> Tuple[str, str]:
        """
        Extrait (hostname, server_relative_site_path) depuis une URL SharePoint.
        Exemples :
        - https://contoso.sharepoint.com/sites/ProjetA -> ('contoso.sharepoint.com', '/sites/ProjetA')
        - https://contoso.sharepoint.com -> ('contoso.sharepoint.com', '')
        """
        raw = (site_url or "").strip()
        if not raw:
            raise SharePointAPIError("L'URL du site SharePoint est obligatoire.")
        if not raw.startswith("http://") and not raw.startswith("https://"):
            raw = "https://" + raw

        parsed = urlparse(raw)
        hostname = parsed.netloc.strip()
        if not hostname:
            raise SharePointAPIError(f"URL SharePoint invalide : '{site_url}'")

        path = parsed.path.rstrip("/")
        # Si l'utilisateur colle une URL complète vers Shared Documents / Forms / _layouts, isoler la racine du site
        for marker in ["/Shared Documents", "/Documents", "/_layouts", "/SitePages", "/Forms"]:
            idx = path.lower().find(marker.lower())
            if idx != -1:
                path = path[:idx].rstrip("/")
                break

        return hostname, path

    async def resolve_site(self, creds: Dict[str, str], site_url: str) -> Dict[str, Any]:
        """Résout un site SharePoint à partir de son URL."""
        hostname, site_path = self.parse_site_url(site_url)
        if site_path:
            encoded_path = quote(site_path, safe="/")
            endpoint = f"/sites/{hostname}:{encoded_path}"
        else:
            endpoint = f"/sites/{hostname}"

        data = await self._graph_get(creds, endpoint)
        return {
            "id": data.get("id"),
            "name": data.get("displayName") or data.get("name") or hostname,
            "web_url": data.get("webUrl") or site_url,
        }

    async def list_drives(self, creds: Dict[str, str], site_id: str) -> List[Dict[str, Any]]:
        """Liste les bibliothèques de documents (drives) d'un site SharePoint."""
        data = await self._graph_get(creds, f"/sites/{site_id}/drives")
        drives = []
        for d in data.get("value", []):
            drives.append({
                "id": d.get("id"),
                "name": d.get("name"),
                "web_url": d.get("webUrl"),
                "drive_type": d.get("driveType"),
            })
        return drives

    async def resolve_drive(
        self, creds: Dict[str, str], site_id: str, drive_name: Optional[str] = None
    ) -> Dict[str, Any]:
        """Résout une bibliothèque de documents par nom/ID, ou retourne la bibliothèque par défaut."""
        target = (drive_name or "").strip()
        if not target:
            d = await self._graph_get(creds, f"/sites/{site_id}/drive")
            return {
                "id": d.get("id"),
                "name": d.get("name") or "Documents",
                "web_url": d.get("webUrl"),
            }

        drives = await self.list_drives(creds, site_id)
        target_low = target.lower()
        for d in drives:
            if (d.get("id") or "").lower() == target_low or (d.get("name") or "").lower() == target_low:
                return d

        # Alias courant SharePoint FR/EN : "Shared Documents" <-> "Documents"
        if target_low in {"shared documents", "documents partages", "documents partagés"}:
            for d in drives:
                if (d.get("name") or "").lower() in {"documents", "shared documents", "documents partagés"}:
                    return d

        available = ", ".join(d.get("name", "") for d in drives)
        raise SharePointAPIError(
            f"Bibliothèque '{target}' introuvable sur le site. Disponibles : {available or 'aucune'}"
        )

    async def list_folder_children(
        self, creds: Dict[str, str], drive_id: str, folder_path: str = ""
    ) -> Dict[str, Any]:
        """Liste les sous-dossiers et fichiers immédiats d'un dossier SharePoint (pour exploration UI)."""
        clean_folder = (folder_path or "").strip().strip("/")
        if clean_folder:
            encoded = quote(clean_folder, safe="/")
            url = f"/drives/{drive_id}/root:/{encoded}:/children"
        else:
            url = f"/drives/{drive_id}/root/children"

        folders = []
        files = []
        next_url: Optional[str] = url

        while next_url:
            data = await self._graph_get(creds, next_url)
            for item in data.get("value", []):
                name = item.get("name", "")
                rel_path = f"{clean_folder}/{name}" if clean_folder else name
                if "folder" in item:
                    folders.append({
                        "id": item.get("id"),
                        "name": name,
                        "path": rel_path,
                        "child_count": item.get("folder", {}).get("childCount", 0),
                    })
                elif "file" in item:
                    files.append({
                        "id": item.get("id"),
                        "name": name,
                        "path": rel_path,
                        "size": item.get("size", 0),
                        "last_modified": item.get("lastModifiedDateTime"),
                    })
            next_url = data.get("@odata.nextLink")

        return {
            "folder_path": clean_folder,
            "folders": sorted(folders, key=lambda x: x["name"].lower()),
            "files": sorted(files, key=lambda x: x["name"].lower()),
        }

    @staticmethod
    def _parse_iso_timestamp(iso_str: Optional[str]) -> int:
        if not iso_str:
            return int(time.time())
        try:
            dt = datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return int(dt.timestamp())
        except Exception:
            return int(time.time())

    async def list_files(
        self,
        creds: Dict[str, str],
        drive_id: str,
        folder_path: str = "",
        recursive: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Liste tous les fichiers d'un répertoire SharePoint (lecture seule, avec pagination et récursion optionnelle).
        """
        results: List[Dict[str, Any]] = []
        base_folder = (folder_path or "").strip().strip("/")

        async def _walk(current_folder: str, rel_prefix: str):
            if current_folder:
                encoded = quote(current_folder, safe="/")
                next_url: Optional[str] = f"/drives/{drive_id}/root:/{encoded}:/children"
            else:
                next_url = f"/drives/{drive_id}/root/children"

            while next_url:
                data = await self._graph_get(creds, next_url)
                for item in data.get("value", []):
                    name = item.get("name", "")
                    if not name:
                        continue
                    item_rel = f"{rel_prefix}/{name}" if rel_prefix else name

                    if "folder" in item:
                        if recursive:
                            sub_remote = f"{current_folder}/{name}" if current_folder else name
                            await _walk(sub_remote, item_rel)
                    elif "file" in item:
                        lm = item.get("lastModifiedDateTime")
                        results.append({
                            "id": item.get("id"),
                            "name": name,
                            "relative_path": item_rel,
                            "size": int(item.get("size") or 0),
                            "last_modified": lm,
                            "last_modified_ts": self._parse_iso_timestamp(lm),
                            "etag": item.get("eTag") or "",
                            "ctag": item.get("cTag") or "",
                            "web_url": item.get("webUrl") or "",
                            "download_url": item.get("@microsoft.graph.downloadUrl") or "",
                        })
                next_url = data.get("@odata.nextLink")

        await _walk(base_folder, "")
        return results

    async def download_file(
        self,
        creds: Dict[str, str],
        drive_id: str,
        item_id: str,
        destination_path: str,
        download_url: Optional[str] = None,
        mtime_ts: Optional[int] = None,
    ) -> str:
        """
        Télécharge un fichier SharePoint en lecture seule (GET) vers destination_path
        via un fichier temporaire `.part` puis remplacement atomique.
        """
        os.makedirs(os.path.dirname(destination_path), exist_ok=True)
        part_path = f"{destination_path}.part"

        try:
            async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
                if download_url:
                    # L'URL pré-signée @microsoft.graph.downloadUrl ne doit pas recevoir d'en-tête Authorization
                    resp_ctx = client.stream("GET", download_url)
                else:
                    token = await self.get_access_token(creds)
                    content_url = f"{GRAPH_BASE_URL}/drives/{drive_id}/items/{item_id}/content"
                    resp_ctx = client.stream("GET", content_url, headers={"Authorization": f"Bearer {token}"})

                async with resp_ctx as resp:
                    if resp.status_code >= 400:
                        body = await resp.aread()
                        raise SharePointAPIError(
                            f"Échec téléchargement SharePoint ({resp.status_code}) : {body.decode('utf-8', errors='ignore')[:300]}"
                        )
                    with open(part_path, "wb") as f_out:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            if chunk:
                                f_out.write(chunk)

            os.replace(part_path, destination_path)
            if mtime_ts:
                try:
                    os.utime(destination_path, (mtime_ts, mtime_ts))
                except Exception:
                    pass
            return destination_path
        except Exception:
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except Exception:
                    pass
            raise

    async def test_connection(
        self, creds: Dict[str, str], site_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """Teste l'authentification par certificat et optionnellement l'accès en lecture au site SharePoint."""
        await self.get_access_token(creds, force_refresh=True)
        result: Dict[str, Any] = {
            "status": "success",
            "authenticated": True,
            "message": "Authentification Entra ID par certificat réussie (jeton Microsoft Graph obtenu).",
        }

        if site_url and site_url.strip():
            site = await self.resolve_site(creds, site_url.strip())
            drives = await self.list_drives(creds, site["id"])
            result["site"] = site
            result["drives"] = drives
            result["message"] = (
                f"Connexion réussie au site '{site['name']}' ({len(drives)} bibliothèque(s) accessible(s) en lecture)."
            )

        return result


# Instance singleton
sharepoint_client = SharePointClient()
