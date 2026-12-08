import os
import re
import json
import time
import uuid
import base64
import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import urlparse, quote, unquote

import httpx
import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography import x509

from app.core.config import settings
from app.core.logger import log_event

SHAREPOINT_CONFIG_FILE = os.path.join(settings.STORAGE_DIR, "sharepoint_config.json")
GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"


class SharePointAuthError(Exception):
    """Erreur d'authentification Entra ID / certificat pour SharePoint."""


class SharePointAPIError(Exception):
    """Erreur lors d'un appel SharePoint REST ou Microsoft Graph API (lecture seule)."""


class SharePointClient:
    """
    Client SharePoint Online strictement en LECTURE SEULE (GET uniquement)
    supportant deux modes sélectionnables :
    - `rest`  : API REST SharePoint native (`https://<org>.sharepoint.com/.../_api/web/...`)
                avec scope `https://<org>.sharepoint.com/.default` (aucun flux vers graph.microsoft.com requis).
    - `graph` : Microsoft Graph API (`https://graph.microsoft.com/v1.0/...`)
                avec scope `https://graph.microsoft.com/.default`.

    Authentification applicative Entra ID par certificat :
    - tenant_id
    - client_id
    - cert_thumbprint (SHA-1 hex)
    - cert_path (.pem / .key / .pfx / .p12)
    - cert_password (optionnel)
    """

    def __init__(self):
        # Cache des tokens OAuth2 indexé par (tenant_id, client_id, thumbprint, cert_path, scope)
        self._token_cache: Dict[Tuple[str, str, str, str, str], Tuple[str, float]] = {}

    @staticmethod
    def normalize_api_mode(mode: Optional[str], default: str = "rest") -> str:
        val = (mode or "").strip().lower()
        if val in {"rest", "graph"}:
            return val
        return default if default in {"rest", "graph"} else "rest"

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
        """Persiste la configuration globale SharePoint (sans écraser les secrets masqués)."""
        os.makedirs(settings.STORAGE_DIR, exist_ok=True)
        existing = self.get_saved_global_config()
        effective = self.get_effective_global_config()

        new_cfg = {
            "api_mode": self.normalize_api_mode(
                config.get("api_mode") or existing.get("api_mode") or settings.SHAREPOINT_API_MODE
            ),
            "tenant_id": (config.get("tenant_id") or "").strip(),
            "client_id": (config.get("client_id") or "").strip(),
            "cert_thumbprint": effective.get("cert_thumbprint", ""),
            "cert_path": (config.get("cert_path") or "").strip(),
            "cert_password": effective.get("cert_password", ""),
            "test_site_url": (config.get("test_site_url") if "test_site_url" in config else existing.get("test_site_url", "") or "").strip(),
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

        self._token_cache.clear()
        log_event("SHAREPOINT", f"🔧 Configuration globale SharePoint mise à jour (mode: {new_cfg['api_mode'].upper()}).")
        return self.get_public_global_config()

    def get_effective_global_config(self) -> Dict[str, str]:
        """Fusionne la config persistée (prioritaire) avec les variables d'environnement (.env)."""
        saved = self.get_saved_global_config()
        return {
            "api_mode": self.normalize_api_mode(saved.get("api_mode") or settings.SHAREPOINT_API_MODE),
            "tenant_id": (saved.get("tenant_id") or settings.SHAREPOINT_TENANT_ID or "").strip(),
            "client_id": (saved.get("client_id") or settings.SHAREPOINT_CLIENT_ID or "").strip(),
            "cert_thumbprint": self.normalize_thumbprint(
                saved.get("cert_thumbprint") or settings.SHAREPOINT_CERT_THUMBPRINT or ""
            ),
            "cert_path": (saved.get("cert_path") or settings.SHAREPOINT_CERT_PATH or "").strip(),
            "cert_password": saved.get("cert_password") or settings.SHAREPOINT_CERT_PASSWORD or "",
            "test_site_url": (saved.get("test_site_url") or "").strip(),
        }

    def get_public_global_config(self) -> Dict[str, Any]:
        """Retourne la configuration globale pour l'édition sans exposer le mot de passe en clair."""
        eff = self.get_effective_global_config()
        cert_exists = bool(eff["cert_path"] and os.path.isfile(eff["cert_path"]))
        configured = bool(eff["tenant_id"] and eff["client_id"] and eff["cert_path"])
        return {
            "api_mode": eff["api_mode"],
            "tenant_id": eff["tenant_id"],
            "client_id": eff["client_id"],
            "cert_thumbprint": eff["cert_thumbprint"],
            "has_cert_thumbprint": bool(eff["cert_thumbprint"]),
            "cert_path": eff["cert_path"],
            "has_cert_password": bool(eff["cert_password"]),
            "test_site_url": eff["test_site_url"],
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
        override_mode = (overrides.get("api_mode") or "").strip().lower()
        effective_mode = override_mode if override_mode in {"rest", "graph"} else base["api_mode"]
        return {
            "api_mode": effective_mode,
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

        if ext in {".pfx", ".p12"} or not raw_bytes.lstrip().startswith(b"-----BEGIN"):
            try:
                private_key, cert_obj, _ = pkcs12.load_key_and_certificates(raw_bytes, pwd_bytes)
            except Exception as pfx_err:
                if ext in {".pfx", ".p12"}:
                    raise SharePointAuthError(
                        f"Impossible de charger le certificat PFX/P12 '{cert_path}' : {pfx_err}"
                    ) from pfx_err

        if private_key is None:
            try:
                private_key = serialization.load_pem_private_key(raw_bytes, password=pwd_bytes)
            except Exception as pem_err:
                raise SharePointAuthError(
                    f"Impossible de charger la clé privée PEM '{cert_path}' : {pem_err}"
                ) from pem_err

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

    async def get_access_token(
        self,
        creds: Dict[str, str],
        scope: str = GRAPH_SCOPE,
        force_refresh: bool = False,
    ) -> str:
        """Obtient (ou récupère depuis le cache) un access token Entra ID pour le scope demandé."""
        cache_key = (
            creds.get("tenant_id", ""),
            creds.get("client_id", ""),
            self.normalize_thumbprint(creds.get("cert_thumbprint", "")),
            creds.get("cert_path", ""),
            scope,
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
            "scope": scope,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
            "grant_type": "client_credentials",
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(token_url, data=form_data)
        except Exception as net_err:
            detail = str(net_err).strip() or repr(net_err)
            raise SharePointAuthError(
                f"Erreur réseau ({type(net_err).__name__}) lors de l'authentification Entra ID ({token_url}) : {detail}"
            ) from net_err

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

    # =========================================================================
    # REQUÊTES HTTP GET (LECTURE SEULE) : GRAPH & SHAREPOINT REST
    # =========================================================================

    async def _http_get_json(
        self,
        creds: Dict[str, str],
        full_url: str,
        scope: str,
        accept_header: str = "application/json",
        params: Optional[Dict[str, str]] = None,
        mode_label: str = "Microsoft Graph",
    ) -> Dict[str, Any]:
        """Exécute uniquement une requête HTTP GET (garantie lecture seule)."""
        token = await self.get_access_token(creds, scope=scope)

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.get(
                    full_url,
                    headers={"Authorization": f"Bearer {token}", "Accept": accept_header},
                    params=params,
                )

            if resp.status_code == 401:
                token = await self.get_access_token(creds, scope=scope, force_refresh=True)
                async with httpx.AsyncClient(timeout=60.0) as client:
                    resp = await client.get(
                        full_url,
                        headers={"Authorization": f"Bearer {token}", "Accept": accept_header},
                        params=params,
                    )
        except httpx.TimeoutException as tex:
            detail = str(tex).strip() or "délai dépassé (60s)"
            host = urlparse(full_url).netloc
            raise SharePointAPIError(
                f"Timeout ({type(tex).__name__}) sur {mode_label} GET {full_url} : {detail}. "
                f"Vérifiez l'ouverture de flux réseau/pare-feu vers {host}."
            ) from tex
        except httpx.HTTPError as hex_err:
            detail = str(hex_err).strip() or repr(hex_err)
            raise SharePointAPIError(
                f"Erreur réseau ({type(hex_err).__name__}) sur {mode_label} GET {full_url} : {detail}"
            ) from hex_err

        if resp.status_code >= 400:
            try:
                err_body = resp.json()
                err_obj = err_body.get("error") or err_body.get("odata.error") or {}
                if isinstance(err_obj, dict):
                    msg_val = err_obj.get("message")
                    msg = msg_val.get("value") if isinstance(msg_val, dict) else (msg_val or resp.text)
                else:
                    msg = str(err_obj) or resp.text
            except Exception:
                msg = resp.text[:400]

            hint = ""
            if resp.status_code in {401, 403}:
                if mode_label == "SharePoint REST":
                    hint = " (Vérifiez la permission applicative Entra ID : SharePoint -> Sites.Read.All ou Sites.Selected)"
                else:
                    hint = " (Vérifiez la permission applicative Entra ID : Microsoft Graph -> Sites.Read.All ou Sites.Selected)"
            raise SharePointAPIError(f"Erreur {mode_label} ({resp.status_code}) : {msg}{hint}")

        return resp.json()

    async def _graph_get(self, creds: Dict[str, str], url: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        full_url = url if url.startswith("http") else f"{GRAPH_BASE_URL}{url}"
        return await self._http_get_json(
            creds=creds,
            full_url=full_url,
            scope=GRAPH_SCOPE,
            accept_header="application/json",
            params=params,
            mode_label="Microsoft Graph",
        )

    async def _rest_get(self, creds: Dict[str, str], site_base_url: str, endpoint_path: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        hostname = urlparse(site_base_url).netloc
        scope = f"https://{hostname}/.default"
        full_url = endpoint_path if endpoint_path.startswith("http") else f"{site_base_url.rstrip('/')}{endpoint_path}"
        return await self._http_get_json(
            creds=creds,
            full_url=full_url,
            scope=scope,
            accept_header="application/json;odata=nometadata",
            params=params,
            mode_label="SharePoint REST",
        )

    # =========================================================================
    # UTILITAIRES COMMUNS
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

        path = unquote(parsed.path).rstrip("/")
        for marker in ["/Shared Documents", "/Documents partagés", "/Documents partages", "/Documents", "/_layouts", "/SitePages", "/Forms"]:
            idx = path.lower().find(marker.lower())
            if idx != -1:
                path = path[:idx].rstrip("/")
                break

        return hostname, path

    @staticmethod
    def _parse_iso_timestamp(iso_str: Optional[str]) -> int:
        if not iso_str:
            return int(time.time())
        try:
            dt = datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return int(dt.timestamp())
        except Exception:
            return int(time.time())

    @staticmethod
    def _rest_items(data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Extrait la liste d'éléments d'une réponse OData SharePoint (nometadata ou verbose)."""
        if isinstance(data.get("value"), list):
            return data["value"]
        d = data.get("d")
        if isinstance(d, dict) and isinstance(d.get("results"), list):
            return d["results"]
        return []

    @staticmethod
    def _encode_sp_decoded_url(server_relative_path: str) -> str:
        """Encode proprement un chemin pour GetFolderByServerRelativePath(decodedurl='...')."""
        escaped = server_relative_path.replace("'", "''")
        return quote(escaped, safe="/")

    @staticmethod
    def _build_rest_folder_url(drive_root_url: str, folder_path: str) -> str:
        """Construit le ServerRelativeUrl complet d'un dossier dans une bibliothèque SharePoint."""
        root = drive_root_url.rstrip("/")
        clean = unquote((folder_path or "").strip()).strip("/")
        if not clean:
            return root
        # Éviter de dupliquer le préfixe si l'utilisateur a collé le chemin relatif complet
        if clean.lower().startswith(root.lstrip("/").lower()):
            return "/" + clean
        return f"{root}/{clean}"

    # =========================================================================
    # OPÉRATIONS SHAREPOINT UNIFIÉES (DISPATCH REST / GRAPH)
    # =========================================================================

    async def resolve_site(self, creds: Dict[str, str], site_url: str) -> Dict[str, Any]:
        """Résout un site SharePoint à partir de son URL (en mode REST natif ou Graph)."""
        hostname, site_path = self.parse_site_url(site_url)
        mode = self.normalize_api_mode(creds.get("api_mode"))

        if mode == "rest":
            site_base_url = f"https://{hostname}{site_path}"
            data = await self._rest_get(
                creds,
                site_base_url,
                "/_api/web",
                params={"$select": "Id,Title,Url,ServerRelativeUrl"},
            )
            web_url = (data.get("Url") or site_base_url).rstrip("/")
            return {
                "id": web_url,
                "site_base_url": web_url,
                "hostname": hostname,
                "server_relative_url": data.get("ServerRelativeUrl") or site_path or "/",
                "name": data.get("Title") or hostname,
                "web_url": web_url,
                "api_mode": "rest",
            }

        if site_path:
            encoded_path = quote(site_path, safe="/")
            endpoint = f"/sites/{hostname}:{encoded_path}"
        else:
            endpoint = f"/sites/{hostname}"

        data = await self._graph_get(creds, endpoint)
        return {
            "id": data.get("id"),
            "site_base_url": f"https://{hostname}{site_path}",
            "hostname": hostname,
            "name": data.get("displayName") or data.get("name") or hostname,
            "web_url": data.get("webUrl") or site_url,
            "api_mode": "graph",
        }

    async def list_drives(self, creds: Dict[str, str], site_id: str) -> List[Dict[str, Any]]:
        """Liste les bibliothèques de documents d'un site SharePoint."""
        mode = self.normalize_api_mode(creds.get("api_mode"))

        if mode == "rest":
            site_base_url = site_id.rstrip("/")
            hostname = urlparse(site_base_url).netloc
            data = await self._rest_get(
                creds,
                site_base_url,
                "/_api/web/lists",
                params={
                    "$filter": "BaseTemplate eq 101 and Hidden eq false",
                    "$expand": "RootFolder",
                    "$select": "Id,Title,RootFolder/ServerRelativeUrl,RootFolder/Name",
                },
            )
            drives = []
            for item in self._rest_items(data):
                rf = item.get("RootFolder") or {}
                root_rel = rf.get("ServerRelativeUrl") or ""
                if not root_rel:
                    continue
                drives.append({
                    "id": root_rel,
                    "list_id": item.get("Id"),
                    "name": item.get("Title") or rf.get("Name") or "Documents",
                    "root_folder_name": rf.get("Name") or "",
                    "root_folder_url": root_rel,
                    "site_base_url": site_base_url,
                    "web_url": f"https://{hostname}{root_rel}",
                    "drive_type": "documentLibrary",
                })
            return drives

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
        mode = self.normalize_api_mode(creds.get("api_mode"))
        target = (drive_name or "").strip()

        if mode == "rest":
            drives = await self.list_drives(creds, site_id)
            if not drives:
                raise SharePointAPIError("Aucune bibliothèque de documents trouvée sur ce site SharePoint.")
            if not target:
                for d in drives:
                    if (d.get("root_folder_name") or "").lower() in {"shared documents", "documents"} or (d.get("name") or "").lower() in {"documents", "shared documents", "documents partagés"}:
                        return d
                return drives[0]

            target_low = target.lower()
            for d in drives:
                if (
                    (d.get("id") or "").lower() == target_low
                    or (d.get("name") or "").lower() == target_low
                    or (d.get("root_folder_name") or "").lower() == target_low
                ):
                    return d

            if target_low in {"shared documents", "documents", "documents partages", "documents partagés"}:
                for d in drives:
                    if (d.get("root_folder_name") or "").lower() in {"shared documents", "documents"} or (d.get("name") or "").lower() in {"documents", "shared documents", "documents partagés"}:
                        return d

            available = ", ".join(d.get("name", "") for d in drives)
            raise SharePointAPIError(
                f"Bibliothèque '{target}' introuvable sur le site. Disponibles : {available or 'aucune'}"
            )

        # Mode Graph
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

        if target_low in {"shared documents", "documents partages", "documents partagés"}:
            for d in drives:
                if (d.get("name") or "").lower() in {"documents", "shared documents", "documents partagés"}:
                    return d

        available = ", ".join(d.get("name", "") for d in drives)
        raise SharePointAPIError(
            f"Bibliothèque '{target}' introuvable sur le site. Disponibles : {available or 'aucune'}"
        )

    async def list_folder_children(
        self,
        creds: Dict[str, str],
        drive_id: str,
        folder_path: str = "",
        site_base_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Liste les sous-dossiers et fichiers immédiats d'un dossier SharePoint (pour exploration UI)."""
        clean_folder = unquote((folder_path or "").strip()).strip("/")
        mode = self.normalize_api_mode(creds.get("api_mode"))

        if mode == "rest":
            if not site_base_url:
                raise SharePointAPIError("site_base_url est requis en mode SharePoint REST.")
            target_rel = self._build_rest_folder_url(drive_id, clean_folder)
            enc = self._encode_sp_decoded_url(target_rel)

            folders_data = await self._rest_get(
                creds,
                site_base_url,
                f"/_api/web/GetFolderByServerRelativePath(decodedurl='{enc}')/Folders",
                params={"$select": "Name,ServerRelativeUrl,ItemCount"},
            )
            files_data = await self._rest_get(
                creds,
                site_base_url,
                f"/_api/web/GetFolderByServerRelativePath(decodedurl='{enc}')/Files",
                params={"$select": "Name,ServerRelativeUrl,Length,TimeLastModified,UniqueId"},
            )

            folders = []
            for f in self._rest_items(folders_data):
                name = f.get("Name") or ""
                if not name or name.lower() == "forms":
                    continue
                rel_path = f"{clean_folder}/{name}" if clean_folder else name
                folders.append({
                    "id": f.get("ServerRelativeUrl") or rel_path,
                    "name": name,
                    "path": rel_path,
                    "child_count": int(f.get("ItemCount") or 0),
                })

            files = []
            for f in self._rest_items(files_data):
                name = f.get("Name") or ""
                if not name:
                    continue
                rel_path = f"{clean_folder}/{name}" if clean_folder else name
                files.append({
                    "id": f.get("UniqueId") or f.get("ServerRelativeUrl") or rel_path,
                    "name": name,
                    "path": rel_path,
                    "size": int(f.get("Length") or 0),
                    "last_modified": f.get("TimeLastModified"),
                })

            return {
                "folder_path": clean_folder,
                "folders": sorted(folders, key=lambda x: x["name"].lower()),
                "files": sorted(files, key=lambda x: x["name"].lower()),
            }

        # Mode Graph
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
    def parse_version_folder(name: str) -> Optional[Tuple[int, ...]]:
        """
        Extrait un tuple numérique comparable depuis le début d'un nom de répertoire de version.
        Gère les suffixes textuels et les segments multiples (.x / .*).
        Exemples :
          '2024.2.x.x Matisse 1.2' -> (2024, 2, 0, 0)
          '2024.x'                 -> (2024, 0)
          '2024.3.5'               -> (2024, 3, 5)
          '2027.1'                 -> (2027, 1)
          '2027.10'                -> (2027, 10)
          '2024'                   -> (2024, 0)
          'v2027.2 - Livraison'    -> (2027, 2)
          'archive'                -> None
          'Globale'                -> None
          '01 - DAG'               -> None
        """
        if not name:
            return None
        clean = name.strip()
        # 1) Version multi-segments en début de nom : ex. '2024.2.x.x Matisse 1.2', '2024.x', '2024.3.5', 'v2027.1'
        m = re.match(
            r"^[vV]?(\d{2,4})((?:[._](?:\d+|[xX*]))+)(?=$|[\s_\-/(\[])",
            clean,
        )
        if m:
            parts: List[int] = [int(m.group(1))]
            tail = m.group(2)
            for seg in re.split(r"[._]", tail):
                if not seg:
                    continue
                parts.append(0 if seg.lower() in {"x", "*"} else int(seg))
            return tuple(parts)

        # 2) Année 4 chiffres seule en début de nom (ex: '2024' ou '2024 Livraison')
        m_year = re.match(r"^[vV]?(\d{4})(?=$|[\s_\-/(\[])", clean)
        if m_year:
            return (int(m_year.group(1)), 0)

        return None

    @classmethod
    def parse_min_version_threshold(cls, spec: Optional[str]) -> Optional[Tuple[int, ...]]:
        """Parse une contrainte utilisateur comme '2024', '2024.3', '2027.0', '2027.*', '>=2024.3'."""
        if not spec:
            return None
        cleaned = re.sub(r"^[><=\s]+", "", str(spec).strip())
        if not cleaned:
            return None
        return cls.parse_version_folder(cleaned)

    @staticmethod
    def compare_version_tuples(a: Tuple[int, ...], b: Tuple[int, ...]) -> int:
        """Compare deux tuples de version en complétant par des zéros à droite."""
        max_len = max(len(a), len(b))
        pa = a + (0,) * (max_len - len(a))
        pb = b + (0,) * (max_len - len(b))
        return (pa > pb) - (pa < pb)

    async def list_files(
        self,
        creds: Dict[str, str],
        drive_id: str,
        folder_path: str = "",
        recursive: bool = True,
        site_base_url: Optional[str] = None,
        min_version_folder: Optional[str] = None,
        included_folders: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Liste les fichiers d'un répertoire SharePoint (lecture seule, avec récursion optionnelle).
        Si `min_version_folder` (ex: '2024', '2024.3') et/ou `included_folders` (noms explicites)
        sont renseignés, seuls les sous-dossiers de premier niveau correspondants sont parcourus.
        """
        results: List[Dict[str, Any]] = []
        base_folder = unquote((folder_path or "").strip()).strip("/")
        mode = self.normalize_api_mode(creds.get("api_mode"))
        min_ver = self.parse_min_version_threshold(min_version_folder)
        included_set = {
            str(n).strip().lower()
            for n in (included_folders or [])
            if str(n).strip()
        }
        has_top_filter = (min_ver is not None) or bool(included_set)

        if mode == "rest":
            if not site_base_url:
                raise SharePointAPIError("site_base_url est requis en mode SharePoint REST.")
            hostname = urlparse(site_base_url).netloc
            start_rel = self._build_rest_folder_url(drive_id, base_folder)

            async def _walk_rest(
                current_server_rel: str,
                rel_prefix: str,
                depth: int = 0,
                version_folder: str = "",
                version_folder_tuple: Tuple[int, ...] = (),
            ):
                enc = self._encode_sp_decoded_url(current_server_rel)
                # Si filtrage de 1er niveau actif, on ignore les fichiers en vrac à la racine (depth == 0)
                if not (has_top_filter and depth == 0):
                    files_data = await self._rest_get(
                        creds,
                        site_base_url,
                        f"/_api/web/GetFolderByServerRelativePath(decodedurl='{enc}')/Files",
                        params={"$select": "Name,ServerRelativeUrl,Length,TimeLastModified,ETag,UniqueId"},
                    )
                    for f in self._rest_items(files_data):
                        name = f.get("Name") or ""
                        if not name:
                            continue
                        item_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                        lm = f.get("TimeLastModified")
                        srv_rel = f.get("ServerRelativeUrl") or f"{current_server_rel.rstrip('/')}/{name}"
                        results.append({
                            "id": f.get("UniqueId") or srv_rel,
                            "name": name,
                            "relative_path": item_rel,
                            "server_relative_url": srv_rel,
                            "size": int(f.get("Length") or 0),
                            "last_modified": lm,
                            "last_modified_ts": self._parse_iso_timestamp(lm),
                            "etag": f.get("ETag") or "",
                            "ctag": "",
                            "web_url": f"https://{hostname}{srv_rel}",
                            "download_url": "",
                            "version_folder": version_folder,
                            "version_folder_tuple": list(version_folder_tuple),
                        })

                if recursive or (has_top_filter and depth == 0):
                    folders_data = await self._rest_get(
                        creds,
                        site_base_url,
                        f"/_api/web/GetFolderByServerRelativePath(decodedurl='{enc}')/Folders",
                        params={"$select": "Name,ServerRelativeUrl"},
                    )
                    raw_subs = [
                        sub for sub in self._rest_items(folders_data)
                        if (sub.get("Name") or "") and (sub.get("Name") or "").lower() != "forms"
                    ]

                    if has_top_filter and depth == 0:
                        kept_subs = []
                        skipped_names = []
                        for sub in raw_subs:
                            sub_name = sub.get("Name") or ""
                            v_tuple = self.parse_version_folder(sub_name)
                            in_manual = sub_name.strip().lower() in included_set
                            matches_ver = (
                                min_ver is not None
                                and v_tuple is not None
                                and self.compare_version_tuples(v_tuple, min_ver) >= 0
                            )
                            if matches_ver or in_manual:
                                kept_subs.append((v_tuple or (), sub))
                            else:
                                skipped_names.append(sub_name)
                        # Parcourir de la version la plus récente vers la plus ancienne
                        kept_subs.sort(key=lambda x: x[0], reverse=True)
                        log_event(
                            "SHAREPOINT",
                            f"🔎 [FILTRE RÉPERTOIRES] Répertoires retenus : "
                            f"{[s.get('Name') for _, s in kept_subs]} | Ignorés : {skipped_names}"
                        )
                        for v_tuple, sub in kept_subs:
                            sub_name = sub.get("Name") or ""
                            sub_srv_rel = sub.get("ServerRelativeUrl") or f"{current_server_rel.rstrip('/')}/{sub_name}"
                            await _walk_rest(sub_srv_rel, sub_name, depth + 1, sub_name, v_tuple)
                    else:
                        for sub in raw_subs:
                            sub_name = sub.get("Name") or ""
                            sub_srv_rel = sub.get("ServerRelativeUrl") or f"{current_server_rel.rstrip('/')}/{sub_name}"
                            sub_prefix = f"{rel_prefix}/{sub_name}" if rel_prefix else sub_name
                            await _walk_rest(sub_srv_rel, sub_prefix, depth + 1, version_folder, version_folder_tuple)

            await _walk_rest(start_rel, "", 0, "", ())
            return results

        # Mode Graph
        async def _walk_graph(
            current_folder: str,
            rel_prefix: str,
            depth: int = 0,
            version_folder: str = "",
            version_folder_tuple: Tuple[int, ...] = (),
        ):
            if current_folder:
                encoded = quote(current_folder, safe="/")
                next_url: Optional[str] = f"/drives/{drive_id}/root:/{encoded}:/children"
            else:
                next_url = f"/drives/{drive_id}/root/children"

            all_items: List[Dict[str, Any]] = []
            while next_url:
                data = await self._graph_get(creds, next_url)
                all_items.extend(data.get("value", []))
                next_url = data.get("@odata.nextLink")

            if has_top_filter and depth == 0:
                kept_subs = []
                skipped_names = []
                for item in all_items:
                    name = item.get("name", "")
                    if not name or "folder" not in item:
                        continue
                    v_tuple = self.parse_version_folder(name)
                    in_manual = name.strip().lower() in included_set
                    matches_ver = (
                        min_ver is not None
                        and v_tuple is not None
                        and self.compare_version_tuples(v_tuple, min_ver) >= 0
                    )
                    if matches_ver or in_manual:
                        kept_subs.append((v_tuple or (), item))
                    else:
                        skipped_names.append(name)
                kept_subs.sort(key=lambda x: x[0], reverse=True)
                log_event(
                    "SHAREPOINT",
                    f"🔎 [FILTRE RÉPERTOIRES] Répertoires retenus : "
                    f"{[i.get('name') for _, i in kept_subs]} | Ignorés : {skipped_names}"
                )
                for v_tuple, item in kept_subs:
                    name = item.get("name", "")
                    sub_remote = f"{current_folder}/{name}" if current_folder else name
                    await _walk_graph(sub_remote, name, depth + 1, name, v_tuple)
                return

            for item in all_items:
                name = item.get("name", "")
                if not name:
                    continue
                item_rel = f"{rel_prefix}/{name}" if rel_prefix else name

                if "folder" in item:
                    if recursive:
                        sub_remote = f"{current_folder}/{name}" if current_folder else name
                        await _walk_graph(sub_remote, item_rel, depth + 1, version_folder, version_folder_tuple)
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
                        "version_folder": version_folder,
                        "version_folder_tuple": list(version_folder_tuple),
                    })

        await _walk_graph(base_folder, "", 0, "", ())
        return results

    async def download_file(
        self,
        creds: Dict[str, str],
        drive_id: str,
        item_id: str,
        destination_path: str,
        download_url: Optional[str] = None,
        mtime_ts: Optional[int] = None,
        site_base_url: Optional[str] = None,
        server_relative_url: Optional[str] = None,
    ) -> str:
        """
        Télécharge un fichier SharePoint en lecture seule (GET) vers destination_path
        via un fichier temporaire `.part` puis remplacement atomique.
        """
        os.makedirs(os.path.dirname(destination_path), exist_ok=True)
        part_path = f"{destination_path}.part"
        mode = self.normalize_api_mode(creds.get("api_mode"))

        try:
            async with httpx.AsyncClient(timeout=180.0, follow_redirects=True) as client:
                if mode == "rest":
                    if not site_base_url or not server_relative_url:
                        raise SharePointAPIError("site_base_url et server_relative_url sont requis pour télécharger en mode REST.")
                    hostname = urlparse(site_base_url).netloc
                    token = await self.get_access_token(creds, scope=f"https://{hostname}/.default")
                    enc = self._encode_sp_decoded_url(server_relative_url)
                    content_url = f"{site_base_url.rstrip('/')}/_api/web/GetFileByServerRelativePath(decodedurl='{enc}')/$value"
                    resp_ctx = client.stream("GET", content_url, headers={"Authorization": f"Bearer {token}"})
                elif download_url:
                    resp_ctx = client.stream("GET", download_url)
                else:
                    token = await self.get_access_token(creds, scope=GRAPH_SCOPE)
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
        except httpx.TimeoutException as tex:
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except Exception:
                    pass
            detail = str(tex).strip() or "délai dépassé (180s)"
            raise SharePointAPIError(
                f"Timeout ({type(tex).__name__}) lors du téléchargement SharePoint (item {item_id}) : {detail}"
            ) from tex
        except httpx.HTTPError as hex_err:
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except Exception:
                    pass
            detail = str(hex_err).strip() or repr(hex_err)
            raise SharePointAPIError(
                f"Erreur réseau ({type(hex_err).__name__}) lors du téléchargement SharePoint (item {item_id}) : {detail}"
            ) from hex_err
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
        mode = self.normalize_api_mode(creds.get("api_mode"))

        if mode == "rest":
            if not site_url or not site_url.strip():
                raise SharePointAPIError(
                    "En mode API REST SharePoint, renseignez l'URL du site SharePoint pour tester la connexion."
                )
            hostname, _ = self.parse_site_url(site_url.strip())
            scope = f"https://{hostname}/.default"
            await self.get_access_token(creds, scope=scope, force_refresh=True)
            site = await self.resolve_site(creds, site_url.strip())
            drives = await self.list_drives(creds, site["id"])
            return {
                "status": "success",
                "authenticated": True,
                "api_mode": "rest",
                "scope": scope,
                "site": site,
                "drives": drives,
                "message": (
                    f"[REST SharePoint] Connexion réussie au site '{site['name']}' "
                    f"({len(drives)} bibliothèque(s) accessible(s) en lecture, sans Graph)."
                ),
            }

        # Mode Graph
        await self.get_access_token(creds, scope=GRAPH_SCOPE, force_refresh=True)
        result: Dict[str, Any] = {
            "status": "success",
            "authenticated": True,
            "api_mode": "graph",
            "scope": GRAPH_SCOPE,
            "message": "[Microsoft Graph] Authentification Entra ID par certificat réussie (jeton obtenu).",
        }

        if site_url and site_url.strip():
            site = await self.resolve_site(creds, site_url.strip())
            drives = await self.list_drives(creds, site["id"])
            result["site"] = site
            result["drives"] = drives
            result["message"] = (
                f"[Microsoft Graph] Connexion réussie au site '{site['name']}' "
                f"({len(drives)} bibliothèque(s) accessible(s) en lecture)."
            )

        return result


# Instance singleton
sharepoint_client = SharePointClient()
