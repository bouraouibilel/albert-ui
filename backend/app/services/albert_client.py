import asyncio
import base64
import hashlib
import io
import httpx
import json
import os
import time
from typing import Dict, Any, List, Optional, Tuple
from app.core.config import settings

MODELS_CONFIG_FILE = os.path.join(settings.STORAGE_DIR, "models_config.json")

# Import résilient du logger pour éviter tout ModuleNotFoundError
try:
    from app.core.logger import log_event
except ImportError:
    try:
        from core.logger import log_event
    except ImportError:
        def log_event(category: str, message: str, level: str = "INFO"):
            print(f"[{category}] {message}")

class AlbertAPIClient:
    """
    Client HTTP asynchrone pour interagir avec les endpoints de l'API Albert (Etalab / DINUM)
    avec filtrage strict des diagrammes UML, modèle multimodal 24B (mistral-small-3-2-24b-instruct-2506)
    et nettoyage du Markdown pour garantir le bon affichage du bloc Mermaid.js.
    """

    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None):
        self.api_key = api_key or settings.ALBERT_API_KEY
        self.base_url = (base_url or settings.ALBERT_API_BASE_URL).rstrip("/")
        self.headers = {
            "Accept": "application/json"
        }
        if self.api_key:
            self.headers["Authorization"] = f"Bearer {self.api_key}"

        # Cache de découverte et résolution automatique des modèles Albert API (TTL 5 min)
        self._models_cache: List[Dict[str, Any]] = []
        self._models_cache_ts: float = 0.0
        self._models_cache_ttl: float = 300.0
        self._models_report_cache: Optional[Dict[str, Any]] = None
        self._resolved_models: Dict[str, Optional[str]] = {}
        self._failed_vision_models: set = set()
        # Cache SHA-256 des analyses d'images (évite de ré-analyser des logos/images identiques)
        self._vision_result_cache: Dict[str, str] = {}
        self._vision_semaphore: Optional[asyncio.Semaphore] = None

    def _get_vision_semaphore(self) -> asyncio.Semaphore:
        if self._vision_semaphore is None:
            max_conc = max(1, int(getattr(settings, "ALBERT_VISION_MAX_CONCURRENCY", 2) or 2))
            self._vision_semaphore = asyncio.Semaphore(max_conc)
        return self._vision_semaphore

    @staticmethod
    def _prepare_image_for_vision(image_base64: str, mime_type: str, max_side: int = 1024) -> Tuple[str, str]:
        """
        Redimensionne (<= 1024px) et compresse légèrement l'image avant envoi au modèle Vision
        pour réduire fortement la latence et éviter les timeouts sur les modèles 24B/31B.
        """
        try:
            from PIL import Image
            raw_bytes = base64.b64decode(image_base64)
            with Image.open(io.BytesIO(raw_bytes)) as img:
                w, h = img.size
                needs_resize = max(w, h) > max_side
                if not needs_resize and len(raw_bytes) <= 180_000:
                    return image_base64, mime_type
                if needs_resize:
                    img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                if img.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", img.size, (255, 255, 255))
                    if img.mode == "P":
                        img = img.convert("RGBA")
                    bg.paste(img, mask=img.split()[-1] if img.mode in ("RGBA", "LA") else None)
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=82, optimize=True)
                opt_bytes = buf.getvalue()
                if len(opt_bytes) < len(raw_bytes) or needs_resize:
                    return base64.b64encode(opt_bytes).decode("utf-8"), "image/jpeg"
        except Exception:
            pass
        return image_base64, mime_type

    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Récupère la liste des modèles disponibles sur Albert API (/v1/models) avec cache 5 min."""
        now = time.time()
        if (
            not force_refresh
            and self._models_cache
            and (now - self._models_cache_ts) < self._models_cache_ttl
        ):
            return self._models_cache

        if not self.api_key:
            return []

        log_event("ALBERT-API", "📡 Requête GET /v1/models (vérification des modèles disponibles)...")
        async with httpx.AsyncClient(headers=self.headers, timeout=15.0) as client:
            try:
                response = await client.get(f"{self.base_url}/models")
                if response.status_code == 200:
                    data = response.json()
                    raw_models = data if isinstance(data, list) else data.get("data", data.get("models", []))
                    models = [m for m in (raw_models or []) if isinstance(m, dict) and m.get("id")]
                    self._models_cache = models
                    self._models_cache_ts = now
                    log_event("ALBERT-API", f"📥 GET /v1/models -> {len(models)} modèle(s) disponible(s)")
                    return models
                log_event("ALBERT-API", f"⚠️ GET /v1/models HTTP {response.status_code}", level="WARNING")
                return self._models_cache or []
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur GET /v1/models: {e}", level="ERROR")
                return self._models_cache or []

    @staticmethod
    def _model_matches_name(model_obj: Dict[str, Any], target_name: str) -> bool:
        """Vérifie si target_name correspond à l'id ou à l'un des aliases d'un modèle."""
        if not target_name:
            return False
        t = target_name.strip().lower()
        mid = str(model_obj.get("id") or "").strip().lower()
        if mid == t:
            return True
        aliases = model_obj.get("aliases") or []
        if isinstance(aliases, list):
            for a in aliases:
                if str(a).strip().lower() == t:
                    return True
        return False

    @staticmethod
    def _get_candidates_for_capability(models: List[Dict[str, Any]], capability: str) -> List[str]:
        """Retourne les identifiants de modèles compatibles avec une capacité (vision, embedding, rerank, chat)."""
        primary: List[str] = []
        secondary: List[str] = []

        vision_types = {"image-text-to-text", "vision", "multimodal"}
        embed_types = {"text-embeddings-inference", "embedding", "embeddings"}
        rerank_types = {"text-classification", "rerank", "reranker"}
        chat_types = {"text-generation", "image-text-to-text", "chat"}

        vision_hints = (
            "vision", "-vl", "_vl", "pixtral", "mistral-small-3", "gemma-3",
            "llava", "internvl", "multimodal", "openweight-medium", "albert-large", "albert-small"
        )
        embed_hints = ("embed", "bge-m3", "e5-", "gte-", "embeddings")
        rerank_hints = ("rerank", "bge-reranker")

        for m in models:
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            mtype = str(m.get("type") or "").strip().lower()
            aliases = m.get("aliases") or []
            haystack = " ".join([mid] + [str(a) for a in (aliases if isinstance(aliases, list) else [])]).lower()

            if capability == "vision":
                if mtype in vision_types:
                    primary.append(mid)
                elif mtype not in embed_types and mtype not in rerank_types and any(h in haystack for h in vision_hints):
                    secondary.append(mid)
            elif capability == "embedding":
                if mtype in embed_types:
                    primary.append(mid)
                elif any(h in haystack for h in embed_hints):
                    secondary.append(mid)
            elif capability == "rerank":
                if mtype in rerank_types:
                    primary.append(mid)
                elif any(h in haystack for h in rerank_hints):
                    secondary.append(mid)
            elif capability == "chat":
                if mtype in chat_types:
                    primary.append(mid)
                elif mtype not in embed_types and mtype not in rerank_types and not any(h in haystack for h in embed_hints + rerank_hints):
                    secondary.append(mid)

        # Déduplication en préservant l'ordre de priorité
        ordered: List[str] = []
        for cid in primary + secondary:
            if cid not in ordered:
                ordered.append(cid)
        return ordered

    def get_saved_models_config(self) -> Dict[str, str]:
        """Lit les modèles sélectionnés par l'utilisateur dans storage/models_config.json."""
        if not os.path.exists(MODELS_CONFIG_FILE):
            return {}
        try:
            with open(MODELS_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception as e:
            log_event("ALBERT-API", f"⚠️ Erreur lecture models_config.json: {e}", level="WARNING")
            return {}

    def save_models_config(self, config: Dict[str, Optional[str]]) -> Dict[str, str]:
        """Persiste les modèles choisis par l'utilisateur pour les prochaines utilisations."""
        os.makedirs(settings.STORAGE_DIR, exist_ok=True)
        existing = self.get_saved_models_config()
        allowed_keys = ("vision", "embedding", "rerank", "chat")
        new_cfg: Dict[str, str] = {}
        for k in allowed_keys:
            if k in config:
                val = (config.get(k) or "").strip()
                if val:
                    new_cfg[k] = val
            elif existing.get(k):
                new_cfg[k] = str(existing[k]).strip()

        with open(MODELS_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(new_cfg, f, indent=2, ensure_ascii=False)

        # Invalider les caches pour appliquer immédiatement les nouveaux modèles
        self._models_report_cache = None
        self._failed_vision_models.clear()
        self._resolved_models.clear()
        log_event("ALBERT-API", f"💾 Préférences modèles enregistrées : {new_cfg or 'Auto (.env)'}")
        return new_cfg

    async def verify_and_resolve_models(self, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Vérifie la disponibilité des modèles configurés (vision, embedding, rerank, chat)
        avant de démarrer une conversion ou une ingestion, et sélectionne automatiquement
        un modèle alternatif disponible si le modèle configuré n'existe plus sur Albert API.
        Priorité : choix utilisateur (models_config.json) > .env > bascule automatique.
        """
        import datetime

        now = time.time()
        if (
            not force_refresh
            and self._models_report_cache is not None
            and (now - self._models_cache_ts) < self._models_cache_ttl
        ):
            return self._models_report_cache

        if force_refresh:
            self._failed_vision_models.clear()

        models = await self.list_models(force_refresh=force_refresh)
        saved_cfg = self.get_saved_models_config()
        configured_map = {
            "vision": saved_cfg.get("vision") or settings.ALBERT_VISION_MODEL,
            "embedding": saved_cfg.get("embedding") or settings.ALBERT_EMBEDDING_MODEL,
            "rerank": saved_cfg.get("rerank") or settings.ALBERT_RERANK_MODEL,
            "chat": saved_cfg.get("chat") or settings.ALBERT_CHAT_MODEL,
        }

        report: Dict[str, Any] = {
            "checked_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "api_reachable": bool(models),
            "total_models": len(models),
            "saved_config": saved_cfg,
            "all_models": [
                {
                    "id": str(m.get("id")),
                    "type": str(m.get("type") or ""),
                    "aliases": m.get("aliases") if isinstance(m.get("aliases"), list) else [],
                }
                for m in models
            ],
        }

        for cap, configured_name in configured_map.items():
            candidates = self._get_candidates_for_capability(models, cap)
            if cap == "vision":
                candidates = [c for c in candidates if c not in self._failed_vision_models]

            matched_obj = next((m for m in models if self._model_matches_name(m, configured_name)), None)
            # Pour la vision, vérifier aussi que le modèle n'a pas échoué précédemment
            if cap == "vision" and matched_obj and matched_obj.get("id") in self._failed_vision_models:
                matched_obj = None

            if matched_obj:
                resolved_id = str(matched_obj.get("id"))
                status = "ok"
                message = f"Modèle {cap} disponible : {resolved_id}"
            elif candidates:
                resolved_id = candidates[0]
                status = "fallback"
                message = (
                    f"Modèle {cap} configuré ('{configured_name}') introuvable -> "
                    f"bascule automatique sur '{resolved_id}'"
                )
                log_event("ALBERT-API", f"⚠️ {message}", level="WARNING")
            elif not models:
                # API non joignable : conserver la valeur configurée sans bloquer
                resolved_id = configured_name
                status = "unverified"
                message = f"Impossible de joindre /v1/models (utilisation de '{configured_name}' par défaut)"
            else:
                resolved_id = None
                status = "unavailable"
                message = f"Aucun modèle compatible '{cap}' disponible sur Albert API (configuré: '{configured_name}')"
                log_event("ALBERT-API", f"❌ {message}", level="WARNING")

            self._resolved_models[cap] = resolved_id
            report[cap] = {
                "configured": configured_name,
                "saved": saved_cfg.get(cap, ""),
                "resolved": resolved_id,
                "status": status,
                "message": message,
                "available_models": candidates,
            }

        self._models_report_cache = report
        return report

    async def get_vision_candidates(self) -> List[str]:
        """Retourne la liste ordonnée des modèles vision à essayer (résolu d'abord, puis alternatives)."""
        report = await self.verify_and_resolve_models(force_refresh=False)
        vision_info = report.get("vision", {})
        resolved = vision_info.get("resolved")
        avail = list(vision_info.get("available_models") or [])
        ordered: List[str] = []
        if resolved and resolved not in self._failed_vision_models:
            ordered.append(resolved)
        for c in avail:
            if c not in ordered and c not in self._failed_vision_models:
                ordered.append(c)
        return ordered

    @staticmethod
    def _sanitize_mermaid_syntax(code: str) -> str:
        """
        Corrige automatiquement les erreurs de syntaxe courantes des LLM dans Mermaid :
        - Crochets [ ] ou parenthèses non protégés dans les labels de flèches -->|[Label]|
        - Textes de nœuds non quotés contenant des caractères spéciaux ou de la ponctuation (? / : / [ ] / ( ))
        """
        import re
        lines = code.splitlines()
        cleaned_lines = []
        
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith('%%'):
                cleaned_lines.append(line)
                continue
                
            # 1. Corriger les labels d'arêtes: -->|[label]| ou -->|label| en -->|"label"|
            def fix_edge_label(match):
                arrow = match.group(1)
                raw_label = match.group(2).strip()
                # Supprimer les crochets extérieurs si le LLM a mis [texte] dans |...|
                clean_label = raw_label.strip('[]"\'')
                safe_label = clean_label.replace('"', "'")
                return f'{arrow}|"{safe_label}"|'
                
            line = re.sub(r'(-->|-.->|==>|--o|--x|-->o|--)\s*\|([^|]+)\|', fix_edge_label, line)
            
            # 2. Corriger les nœuds avec crochets non quotés ou crochets internes: A[Nom [suite]] ou A[Mot de passe ?]
            def fix_node_brackets(match):
                prefix = match.group(1)
                content = match.group(2).strip()
                if not (content.startswith('"') and content.endswith('"')):
                    safe_content = content.replace('"', "'").replace('[', '(').replace(']', ')')
                    return f'{prefix}["{safe_content}"]'
                return match.group(0)
                
            line = re.sub(r'(\b[a-zA-Z0-9_\-]+)\[([^\]\n]+)\]', fix_node_brackets, line)
            
            # 3. Corriger les parenthèses de nœuds non quotées: A(text) -> A("text")
            def fix_node_parens(match):
                prefix = match.group(1)
                content = match.group(2).strip()
                if not (content.startswith('"') and content.endswith('"')):
                    safe_content = content.replace('"', "'")
                    return f'{prefix}("{safe_content}")'
                return match.group(0)
                
            line = re.sub(r'(\b[a-zA-Z0-9_\-]+)\(([^\)\n]+)\)', fix_node_parens, line)
            
            cleaned_lines.append(line)
            
        return "\n".join(cleaned_lines)

    @staticmethod
    def _clean_vision_response(content: str) -> str:
        """
        Nettoie la réponse pour s'assurer que la transcription Mermaid est strictement valide,
        proprement séparée et sans syntaxe parasite pouvant causer des chevauchements dans le Markdown.
        """
        if not content:
            return ""
        
        text = content.strip()
        
        # 1. Vérifier si le modèle a renvoyé NON_UML ou si c'est une capture d'écran
        if text.upper().startswith("NON_UML") or "NON_UML" in text[:40].upper():
            return ""
            
        # 2. Chercher le bloc ```mermaid ... ``` ou ``` ... ```
        import re
        mermaid_match = re.search(r'```(?:mermaid)?\s*\n(.*?)\n```', text, re.DOTALL | re.IGNORECASE)
        
        if not mermaid_match:
            # Aucun bloc de code valide trouvé
            return ""
            
        mermaid_code = mermaid_match.group(1).strip()
        
        # Mots-clés Mermaid valides officiels
        valid_keywords = (
            "graph ", "graph\n", "graph\r\n",
            "flowchart ", "flowchart\n", "flowchart\r\n",
            "sequencediagram", "classdiagram", "statediagram", "statediagram-v2",
            "erdiagram", "mindmap", "gantt", "pie", "gitgraph", "c4context", "c4container",
            "requirementdiagram", "architecture-beta", "timeline", "journey"
        )
        
        # Trouver la première ligne effective (non-commentaire et non-vide)
        code_lines = [l.strip() for l in mermaid_code.splitlines() if l.strip() and not l.strip().startswith("%%")]
        if not code_lines:
            return ""
            
        first_line = code_lines[0].lower()
        
        # Rejeter les fausses syntaxes PlantUML / pseudo-code d'écran UI (skinparam, @startuml, rectangle as, group as, inputField)
        if any(bad in first_line for bad in ["skinparam", "@startuml", "rectangle ", "group ", "inputfield", "button "]):
            return ""
            
        if not any(first_line.startswith(k) for k in valid_keywords):
            if "-->" in mermaid_code or "---" in mermaid_code or "-.->" in mermaid_code:
                mermaid_code = "flowchart TD\n" + mermaid_code
            else:
                return ""

        # Appliquer la correction de syntaxe Mermaid (labels d'arêtes, nœuds quotés, etc.)
        mermaid_code = AlbertAPIClient._sanitize_mermaid_syntax(mermaid_code)

        # Extraire la description textuelle courte préliminaire
        desc_part = text[:mermaid_match.start()].strip()
        desc_part = re.sub(r'^```[\w]*\n?', '', desc_part).strip()
        
        output_blocks = []
        if desc_part and len(desc_part) > 10 and not desc_part.upper().startswith("NON_UML"):
            output_blocks.append(f"**Description du schéma :** {desc_part}")
            
        output_blocks.append("```mermaid\n" + mermaid_code + "\n```")
        
        return "\n\n".join(output_blocks)

    async def describe_image(
        self, 
        image_base64: str, 
        prompt: Optional[str] = None,
        mime_type: str = "image/png"
    ) -> str:
        """
        Appelle un modèle LLM Vision disponible sur Albert API (vérifié via /v1/models).
        Si le modèle configuré n'existe pas ou rejette les images, bascule automatiquement
        sur le prochain modèle compatible image-text-to-text disponible.
        Détermine si l'image est STRICTEMENT un diagramme UML / d'architecture et nettoie le Mermaid.
        """
        # 1. Déduplication instantanée par empreinte SHA-256 (évite de ré-analyser des logos/images répétés)
        img_hash = hashlib.sha256(image_base64.encode("ascii", errors="ignore")).hexdigest()
        if img_hash in self._vision_result_cache:
            cached_val = self._vision_result_cache[img_hash]
            log_event("LLM-VISION", f"⚡ Image identique déjà analysée (cache SHA-256) -> {'Mermaid réutilisé' if cached_val else 'Non-UML ignoré'}.")
            return cached_val

        candidates = await self.get_vision_candidates()
        if not candidates:
            log_event("LLM-VISION", "⚠️ Aucun modèle Vision/Image disponible sur Albert API — transcription Mermaid ignorée.", level="WARNING")
            return ""

        # 2. Redimensionner/compresser l'image (max 1024px) pour accélérer l'inférence Vision
        opt_b64, opt_mime = self._prepare_image_for_vision(image_base64, mime_type)
        vision_timeout = max(25.0, float(getattr(settings, "ALBERT_VISION_TIMEOUT_SEC", 60.0) or 60.0))

        system_prompt = (
            "Examine très attentivement l'image fournie.\n"
            "RÈGLE STRICTE DE CLASSIFICATION ET DE FORMATAGE :\n"
            "1. Si l'image est une capture d'écran d'application, une interface web, un formulaire, un tableau, une photo, une icône ou TOUT élément qui n'est pas un diagramme UML/Flowchart :\n"
            "   Réponds UNIQUEMENT sur la première ligne : 'NON_UML'. Ne génère AUCUN diagramme ni code Mermaid.\n"
            "2. SI ET SEULEMENT SI l'image est un véritable DIAGRAMME TECHNIQUE (Diagramme de classe, diagramme de séquence, diagramme d'activité, flowchart d'architecture) :\n"
            "   - Donne une courte explication textuelle (1 phrase).\n"
            "   - Insère le code Mermaid commençant OBLIGATOIREMENT par un mot-clé valide (`flowchart TD`, `sequenceDiagram`, `classDiagram`, `stateDiagram-v2`, `erDiagram`).\n"
            "   - RÈGLE DE SYNTAXE MERMAID : Entoure toujours les textes des nœuds et des transitions avec des guillemets doubles : `A[\"Nom du nœud\"] -->|\"Label flèche\"| B[\"Autre nœud\"]`. N'utilise jamais de crochets non protégés dans les labels de flèches `|...|`.\n"
            "```mermaid\n"
            "[code du diagramme valide]\n"
            "```"
        )

        user_prompt = prompt or system_prompt

        def _store_cache(val: str):
            if len(self._vision_result_cache) >= 1000:
                # Purge simple de la moitié la plus ancienne
                for k in list(self._vision_result_cache.keys())[:500]:
                    self._vision_result_cache.pop(k, None)
            self._vision_result_cache[img_hash] = val

        # 3. Limiter la concurrence des appels Vision pour éviter la saturation côté Albert API
        async with self._get_vision_semaphore():
            # Re-vérifier le cache au cas où une tâche concurrente vient d'analyser la même image
            if img_hash in self._vision_result_cache:
                return self._vision_result_cache[img_hash]

            async with httpx.AsyncClient(headers=self.headers, timeout=vision_timeout) as client:
                for model_name in candidates:
                    log_event("LLM-VISION", f"🚀 Analyse image avec le modèle Vision '{model_name}' (timeout {int(vision_timeout)}s)...")
                    payload = {
                        "model": model_name,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": user_prompt},
                                    {"type": "image_url", "image_url": {"url": f"data:{opt_mime};base64,{opt_b64}"}}
                                ]
                            }
                        ],
                        "max_tokens": 800
                    }

                    t0 = time.time()
                    try:
                        response = await client.post(f"{self.base_url}/chat/completions", json=payload)
                        elapsed = round(time.time() - t0, 2)

                        if response.status_code == 200:
                            self._resolved_models["vision"] = model_name
                            res_json = response.json()
                            choices = res_json.get("choices", [])
                            usage = res_json.get("usage", {})
                            tokens_used = usage.get("completion_tokens", 0)

                            if choices:
                                raw_content = choices[0].get("message", {}).get("content", "").strip()
                                if "NON_UML" in raw_content[:30].upper():
                                    log_event("LLM-VISION", f"ℹ️ Image identifiée comme Capture / Non-UML par {model_name} ({elapsed}s). Mermaid ignoré.")
                                    _store_cache("")
                                    return ""

                                cleaned_content = self._clean_vision_response(raw_content)
                                if cleaned_content:
                                    log_event("LLM-VISION", f"✅ Diagramme UML détecté et transcrit en Mermaid.js via {model_name} en {elapsed}s | Tokens: {tokens_used}")
                                else:
                                    log_event("LLM-VISION", f"ℹ️ Aucun bloc Mermaid valide retourné par {model_name} ({elapsed}s).")
                                _store_cache(cleaned_content)
                                return cleaned_content
                            _store_cache("")
                            return ""
                        elif response.status_code in (400, 404, 422):
                            err_preview = response.text[:200]
                            log_event("LLM-VISION", f"⚠️ Modèle '{model_name}' incompatible ou introuvable (HTTP {response.status_code}, {elapsed}s) : {err_preview} -> essai modèle suivant...", level="WARNING")
                            self._failed_vision_models.add(model_name)
                            self._models_report_cache = None
                            continue
                        else:
                            err_preview = response.text[:200]
                            log_event("LLM-VISION", f"⚠️ Erreur HTTP {response.status_code} d'Albert API Vision ({model_name}, {elapsed}s) : {err_preview}", level="WARNING")
                            return ""
                    except httpx.TimeoutException:
                        log_event("LLM-VISION", f"⚠️ Timeout HTTP ({int(vision_timeout)}s) sur le modèle Vision '{model_name}'", level="WARNING")
                        return ""
                    except Exception as e:
                        log_event("LLM-VISION", f"❌ Erreur lors de l'appel LLM Vision ({model_name}): {e}", level="ERROR")
                        return ""

        log_event("LLM-VISION", "❌ Tous les modèles Vision candidats ont échoué sur cette image.", level="WARNING")
        return ""

    async def list_collections(self, visibility: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Liste les collections sur Albert API avec filtres visibility et limit."""
        params = {"limit": limit}
        if visibility and visibility.lower() != "all":
            params["visibility"] = visibility.lower()

        log_event("ALBERT-API", f"📡 Requête GET /v1/collections (visibility={visibility or 'default'}, limit={limit})...")
        async with httpx.AsyncClient(headers=self.headers, timeout=15.0) as client:
            try:
                response = await client.get(f"{self.base_url}/collections", params=params)
                if response.status_code == 422:
                    response = await client.get(f"{self.base_url}/collections")
                if response.status_code == 200:
                    data = response.json()
                    cols = data if isinstance(data, list) else data.get("data", data.get("collections", []))
                    log_event("ALBERT-API", f"📥 GET /v1/collections -> {len(cols)} collection(s) reçue(s)")
                    return cols
                log_event("ALBERT-API", f"⚠️ GET /v1/collections HTTP {response.status_code}", level="WARNING")
                return []
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur GET /v1/collections: {e}", level="ERROR")
                return []

    async def get_collection(self, collection_id: str) -> Optional[Dict[str, Any]]:
        """Récupère les détails d'une collection par ID ou nom."""
        log_event("ALBERT-API", f"📡 Requête GET /v1/collections/{collection_id}...")
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.get(f"{self.base_url}/collections/{collection_id}")
                if response.status_code == 200:
                    return response.json()
                return None
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur GET /v1/collections/{collection_id}: {e}", level="ERROR")
                return None

    async def create_collection(self, name: str, description: str = "", visibility: str = "private") -> Dict[str, Any]:
        """Crée une nouvelle collection sur Albert API."""
        log_event("ALBERT-API", f"🚀 Requête POST /v1/collections (Nom: '{name}', Visibilité: {visibility})...")
        payload = {
            "name": name,
            "description": description,
            "visibility": visibility
        }
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.post(f"{self.base_url}/collections", json=payload)
                if response.status_code in [200, 201]:
                    res_data = response.json()
                    log_event("ALBERT-API", f"✅ Collection '{name}' créée sur Albert API (ID: {res_data.get('id')})")
                    col_id = res_data.get("id")
                    if col_id:
                        details = await self.get_collection(str(col_id))
                        if details:
                            return details
                    return res_data
                log_event("ALBERT-API", f"⚠️ POST /v1/collections HTTP {response.status_code}", level="WARNING")
                return {"id": f"col_{name}", "name": name, "description": description, "visibility": visibility, "status": "created_local"}
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur create_collection: {e}", level="ERROR")
                return {"id": f"col_{name}", "name": name, "description": description, "visibility": visibility, "status": "created_local"}

    async def delete_collection(self, collection_id: str) -> bool:
        """Supprime une collection sur Albert API."""
        log_event("ALBERT-API", f"🗑️ Requête DELETE /v1/collections/{collection_id}...")
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.delete(f"{self.base_url}/collections/{collection_id}")
                return response.status_code in [200, 204]
            except Exception:
                return True

    async def delete_document(self, document_id: str) -> bool:
        """Supprime un document sur Albert API."""
        log_event("ALBERT-API", f"🗑️ Requête DELETE /v1/documents/{document_id}...")
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.delete(f"{self.base_url}/documents/{document_id}")
                if response.status_code in [200, 204]:
                    log_event("ALBERT-API", f"✅ Document #{document_id} supprimé avec succès sur Albert API")
                    return True
                log_event("ALBERT-API", f"⚠️ DELETE /v1/documents/{document_id} HTTP {response.status_code}", level="WARNING")
                return response.status_code == 404
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur delete_document({document_id}): {e}", level="ERROR")
                return True

    async def list_documents(self, collection_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Interroge /v1/documents sur Albert API."""
        params = {"limit": limit}
        if collection_id:
            try:
                params["collection_id"] = int(collection_id)
            except ValueError:
                params["collection_id"] = collection_id

        log_event("ALBERT-API", f"📡 Requête GET /v1/documents (collection_id={collection_id})...")
        async with httpx.AsyncClient(headers=self.headers, timeout=15.0) as client:
            try:
                response = await client.get(f"{self.base_url}/documents", params=params)
                if response.status_code == 422:
                    response = await client.get(f"{self.base_url}/documents")
                if response.status_code == 200:
                    data = response.json()
                    docs = data if isinstance(data, list) else data.get("data", data.get("documents", []))
                    log_event("ALBERT-API", f"📥 GET /v1/documents -> {len(docs)} document(s) trouvé(s)")
                    return docs
                return []
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur list_documents: {e}", level="ERROR")
                return []

    async def get_document_chunks(self, document_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Récupère les morceaux (chunks) d'un document sur Albert API."""
        log_event("ALBERT-API", f"📡 Requête GET /v1/documents/{document_id}/chunks (limit={limit})...")
        params = {"limit": limit}
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.get(f"{self.base_url}/documents/{document_id}/chunks", params=params)
                if response.status_code == 422:
                    response = await client.get(f"{self.base_url}/documents/{document_id}/chunks")
                if response.status_code == 200:
                    data = response.json()
                    chunks = data if isinstance(data, list) else data.get("data", data.get("chunks", []))
                    log_event("ALBERT-API", f"📥 Chunks reçus -> {len(chunks)} extraits pour document #{document_id}")
                    return chunks
                return []
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur get_document_chunks({document_id}): {e}", level="ERROR")
                return []

    async def upload_document(
        self,
        collection_id: str,
        file_path: str,
        filename: str,
        chunk_size: int = 2048,
        chunk_overlap: int = 256,
        preset_separators: str = "markdown"
    ) -> Dict[str, Any]:
        """
        Envoie un fichier Markdown (.md) à une collection Albert API avec la configuration optimale de chunking :
        - chunk_size=2048 : taille idéale pour conserver des sections et sous-tableaux complets
        - chunk_overlap=256 : chevauchement pour éviter toute perte de contexte entre deux paragraphes
        - preset_separators='markdown' : découpage respectant la hiérarchie des titres (#, ##, ###)
        """
        log_event(
            "ALBERT-API",
            f"🚀 Indexation POST /v1/documents -> '{filename}' (collection={collection_id}, "
            f"chunk_size={chunk_size}, overlap={chunk_overlap}, separators={preset_separators})..."
        )
        async with httpx.AsyncClient(headers=self.headers, timeout=120.0) as client:
            try:
                col_val = int(collection_id) if str(collection_id).isdigit() else collection_id
                with open(file_path, "rb") as f:
                    file_bytes = f.read()

                files = {"file": (filename, file_bytes, "text/markdown")}
                data = {
                    "collection_id": col_val,
                    "chunk_size": chunk_size,
                    "chunk_overlap": chunk_overlap,
                    "preset_separators": preset_separators
                }
                response = await client.post(f"{self.base_url}/documents", data=data, files=files)

                # Fallback si la version du serveur Albert ne supporte pas certains paramètres form-data
                if response.status_code == 422:
                    log_event("ALBERT-API", "ℹ️ Repli POST /v1/documents avec paramètres standard...", level="INFO")
                    files_fallback = {"file": (filename, file_bytes, "text/markdown")}
                    response = await client.post(
                        f"{self.base_url}/documents",
                        data={"collection_id": col_val},
                        files=files_fallback
                    )

                if response.status_code in [200, 201]:
                    res_json = response.json()
                    log_event("ALBERT-API", f"✅ Document '{filename}' indexé avec succès dans Albert API (Doc ID: {res_json.get('id')})")
                    return res_json
                log_event("ALBERT-API", f"⚠️ POST /v1/documents HTTP {response.status_code}", level="WARNING")
                return {"id": f"doc_{filename}", "filename": filename, "status": "indexed_local"}
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur upload_document: {e}", level="ERROR")
                return {"id": f"doc_{filename}", "filename": filename, "status": "indexed_local"}

    async def search_chunks(
        self,
        query: str,
        collection_id: str,
        document_id: Optional[str] = None,
        method: str = "hybrid",
        limit: int = 15
    ) -> List[Dict[str, Any]]:
        """
        Interroge l'endpoint officiel POST /v1/search d'Albert API (OpenGateLLM) :
        - Supporte les méthodes 'hybrid' (Sémantique + Lexical BM25 avec RRF), 'semantic' et 'lexical'.
        - Permet de filtrer sur une collection et optionnellement sur un document précis (document_ids).
        """
        col_val = int(collection_id) if str(collection_id).isdigit() else collection_id
        payload: Dict[str, Any] = {
            "collection_ids": [col_val],
            "query": query,
            "method": method if method in ["hybrid", "semantic", "lexical"] else "hybrid",
            "limit": limit
        }
        if payload["method"] == "hybrid":
            payload["rff_k"] = 60

        if document_id and str(document_id).strip():
            doc_val = int(document_id) if str(document_id).isdigit() else document_id
            payload["document_ids"] = [doc_val]

        log_event(
            "ALBERT-API",
            f"🔍 POST /v1/search (method={payload['method']}, collection={col_val}, doc={document_id or 'tous'}, limit={limit})..."
        )
        async with httpx.AsyncClient(headers=self.headers, timeout=45.0) as client:
            try:
                response = await client.post(f"{self.base_url}/search", json=payload)
                # Fallback en mode semantic si le serveur ne supporte pas hybrid ou rff_k
                if response.status_code == 422 and payload.get("method") == "hybrid":
                    payload.pop("rff_k", None)
                    payload["method"] = "semantic"
                    response = await client.post(f"{self.base_url}/search", json=payload)

                if response.status_code == 200:
                    data = response.json()
                    raw_items = data if isinstance(data, list) else data.get("data", data.get("results", data.get("chunks", [])))
                    results = []
                    for item in raw_items:
                        chunk_obj = item.get("chunk", item) if isinstance(item, dict) else {}
                        content = chunk_obj.get("content") or item.get("content") or ""
                        score = item.get("score") or chunk_obj.get("score") or 0.0
                        meta = chunk_obj.get("metadata") or item.get("metadata") or {}
                        doc_name = (
                            meta.get("document_name")
                            or meta.get("name")
                            or meta.get("filename")
                            or item.get("document_name")
                            or ""
                        )
                        if content.strip():
                            results.append({
                                "content": content.strip(),
                                "search_score": round(float(score), 4) if score else 0.0,
                                "document_id": chunk_obj.get("document_id") or item.get("document_id"),
                                "document_name": doc_name,
                                "chunk_id": chunk_obj.get("id") or item.get("id")
                            })
                    log_event("ALBERT-API", f"✅ /v1/search -> {len(results)} extrait(s) pertinent(s) trouvé(s)")
                    return results
                log_event("ALBERT-API", f"⚠️ POST /v1/search HTTP {response.status_code}", level="WARNING")
                return []
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur search_chunks: {e}", level="ERROR")
                return []

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
        max_tokens: int = 1200
    ) -> str:
        """
        Appelle /v1/chat/completions sur Albert API avec le modèle résolu automatiquement.
        """
        report = await self.verify_and_resolve_models(force_refresh=False)
        model_name = (report.get("chat", {}) or {}).get("resolved") or settings.ALBERT_CHAT_MODEL
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": temperature,
            "max_tokens": max_tokens
        }
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.post(f"{self.base_url}/chat/completions", json=payload)
                if response.status_code == 200:
                    res_json = response.json()
                    choices = res_json.get("choices", [])
                    if choices:
                        return choices[0].get("message", {}).get("content", "").strip()
                return ""
            except Exception as e:
                log_event("ALBERT-API", f"❌ Erreur generate_text: {e}", level="ERROR")
                return ""

    async def rerank(
        self, 
        query: str, 
        documents: List[str], 
        top_n: int = 5, 
        model: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Appelle /v1/rerank pour réordonner les candidats avec le modèle Reranker résolu automatiquement."""
        if not documents:
            return []

        if not model:
            report = await self.verify_and_resolve_models(force_refresh=False)
            model = (report.get("rerank", {}) or {}).get("resolved") or settings.ALBERT_RERANK_MODEL

        log_event("LLM-RERANK", f"🔀 Rerank LLM '{model}' -> Évaluation de {len(documents)} extraits pour la question: '{query}'...")
        payload = {
            "model": model,
            "query": query,
            "documents": documents,
            "top_n": top_n
        }

        t0 = time.time()
        async with httpx.AsyncClient(headers=self.headers, timeout=60.0) as client:
            try:
                response = await client.post(f"{self.base_url}/rerank", json=payload)
                elapsed = round(time.time() - t0, 2)
                if response.status_code == 200:
                    data = response.json()
                    raw_results = data.get("results", [])
                    log_event("LLM-RERANK", f"✅ Reranking terminé en {elapsed}s -> {len(raw_results)} extrait(s) réordonné(s)")
                    
                    reranked = []
                    for item in raw_results:
                        idx = item.get("index", 0)
                        score = item.get("relevance_score", 0.0)
                        if 0 <= idx < len(documents):
                            reranked.append({
                                "index": idx,
                                "document": documents[idx],
                                "relevance_score": round(score, 4)
                            })
                    return reranked
                else:
                    log_event("LLM-RERANK", f"⚠️ Erreur HTTP {response.status_code} d'Albert API Rerank ({elapsed}s)", level="WARNING")
                    return []
            except Exception as e:
                log_event("LLM-RERANK", f"❌ Erreur rerank: {e}", level="ERROR")
                return []

albert_client = AlbertAPIClient()

