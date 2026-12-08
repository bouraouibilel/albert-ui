# Documentation — Administration Albert RAG

Interface web et API d'administration dédiées à la préparation, la conversion enrichie en Markdown (`.md`), l'indexation, la synchronisation automatisée et l'évaluation RAG de documents sur **Albert API** (DINUM / Etalab), directement exploitables dans **Open WebUI**.

---

## 1. Vue d'ensemble & Architecture

L'outil centralise tout le cycle de vie documentaire pour un RAG de production :

1. **Pré-conversion universelle en Markdown** (`.pdf`, `.docx`, `.pptx`, `.xlsx`, `.html`, `.txt`, `.md`) avec enrichissement structurel (YAML Front-Matter, tags contextuels de section, tableaux optimisés pour le RAG, extraction d'images et transcription automatique des diagrammes UML/architecture en **Mermaid.js** via le modèle Vision d'Albert API).
2. **Gestion des collections et documents** dans Albert API (création, liaison, inspection des chunks, comparaison de versions, retraitement, export de pack `.zip` autonome).
3. **Ingestion automatisée (Watchers)** depuis des répertoires locaux ou depuis **SharePoint Online** en lecture seule (authentification applicative Microsoft Entra ID par certificat).
4. **Sandbox RAG & Reranking** pour tester la recherche hybride/sémantique/lexicale, le réordonnancement Cross-Encoder (`bge-reranker-v2-m3`) et la génération de réponses ancrées.
5. **Observabilité & Statistiques** (KPI des collections privées, activité LLM/Rerank, suivi par utilisateur et journaux temps réel).

### Architecture logique

```mermaid
flowchart LR
    UI["Interface Web Admin\n(HTML/JS intégré)"] --> API["Backend FastAPI\n(app/main.py)"]
    CLI["Script Batch CLI\n(batch_convert.py)"] --> CONV["DocumentConverter\n(converter.py)"]
    LOCAL["Dossiers Locaux"] --> WATCH["WatcherService\n(watcher_service.py)"]
    SP["SharePoint Online\n(REST natif / Graph)"] --> SPCLI["SharePointClient\n(lecture seule)"]
    SPCLI --> WATCH
    API --> CONV
    API --> WATCH
    API --> ALB["AlbertAPIClient\n(albert_client.py)"]
    WATCH --> CONV
    WATCH --> ALB
    CONV --> ALB
    ALB --> ALBERT["Albert API\n(DINUM / Etalab)"]
    ALBERT --> OWUI["Open WebUI\n(Consommation RAG)"]
    API --> STATIC["/static/images/\n(Images extraites)"]
    STATIC --> OWUI
```

---

## 2. Arborescence du projet

```text
Albert/
├── README.md                          # Guide de démarrage rapide
├── DOCUMENTATION.md                   # Documentation complète (ce fichier)
├── start.bat                          # Lancement rapide sous Windows
├── start.sh                           # Lancement rapide sous Linux (AlmaLinux / Ubuntu)
├── rag-admin.conf                     # Exemple de configuration reverse proxy NGINX
├── style/                             # Feuilles de tokens CSS et charte graphique
│   └── tokens.css
└── backend/
    ├── .env.example                   # Modèle de configuration des variables d'environnement
    ├── requirements.txt               # Dépendances Python
    ├── batch_convert.py               # Utilitaire CLI de conversion et d'indexation par lot
    ├── app/
    │   ├── main.py                    # Point d'entrée FastAPI, middlewares, branding, routes racines
    │   ├── core/
    │   │   ├── config.py              # Chargement de la configuration (.env / Pydantic Settings)
    │   │   └── logger.py              # Journalisation temps réel, métriques de session et conso utilisateurs
    │   ├── api/
    │   │   ├── auth.py                # Authentification administrateur (jeton HMAC-SHA256)
    │   │   ├── collections.py         # Gestion des collections Albert API + métadonnées locales
    │   │   ├── documents.py           # Conversion, ingestion, chunks, comparaison, pack ZIP, reprocess
    │   │   ├── rag.py                 # Sandbox RAG, recherche hybride, reranking et synthèse IA
    │   │   ├── watchers.py            # API de gestion des dossiers d'écoute et historique d'ingestion
    │   │   ├── sharepoint.py          # Configuration, test et exploration SharePoint Online
    │   │   └── stats.py               # Tableau de bord statistique (collections privées, stockage, session)
    │   ├── services/
    │   │   ├── albert_client.py       # Client HTTP asynchrone vers Albert API (/v1/*)
    │   │   ├── converter.py           # Moteur de conversion multi-formats vers Markdown enrichi
    │   │   ├── watcher_service.py     # Service de surveillance en arrière-plan (local + SharePoint)
    │   │   └── sharepoint_client.py   # Client SharePoint Online lecture seule (Entra ID par certificat)
    │   └── templates/
    │       └── index.html             # Interface d'administration monopage (SPA)
    └── storage/                       # Persistance locale (créée automatiquement)
        ├── uploads/                   # Fichiers bruts déposés via le studio
        ├── converted/                 # Fichiers .md convertis + collections_meta.json / documents_meta.json
        ├── images/                    # Images extraites organisées par <collection>/<document>/
        ├── sharepoint_sync/           # Miroir local des fichiers synchronisés depuis SharePoint
        ├── app_settings.json          # Personnalisation UI (nom, sous-titre, logo)
        ├── models_config.json         # Modèles Albert API choisis (Vision, Embedding, Rerank, Chat)
        ├── sharepoint_config.json     # Configuration globale SharePoint persistée
        ├── sharepoint_sync_state.json # État incrémental de synchronisation SharePoint
        ├── watchers_config.json       # Définition des dossiers d'écoute actifs
        └── watchers_history.json      # Historique et suivi temps réel des fichiers traités
```

---

## 3. Installation & Configuration

### 3.1 Prérequis

- **Python 3.10+** (avec `venv` et `pip`)
- Une clé **Albert API** valide (`ALBERT_API_KEY`)
- *(Optionnel)* Un certificat d'application **Microsoft Entra ID** (`.pem`, `.pfx` ou `.p12`) pour la synchronisation SharePoint Online en lecture seule.

Les principales bibliothèques Python (`backend/requirements.txt`) incluent :
`fastapi`, `uvicorn`, `httpx`, `pydantic-settings`, `pymupdf` (PDF), `python-docx` (Word), `python-pptx` (PowerPoint), `openpyxl` (Excel), `beautifulsoup4` / `lxml` (HTML), `Pillow` (images), `PyJWT` et `cryptography` (certificats Entra ID).

### 3.2 Variables d'environnement (`backend/.env`)

Copiez `backend/.env.example` vers `backend/.env` et adaptez les paramètres :

| Variable | Défaut | Description |
| :--- | :--- | :--- |
| `APP_NAME` | `Administration Albert RAG` | Nom affiché dans l'interface (modifiable aussi depuis l'UI) |
| `APP_SUBTITLE` | `Conversion .md & Gestion des Collections` | Sous-titre affiché dans l'interface |
| `APP_LOGO_TEXT` | *(1re lettre de `APP_NAME`)* | Texte court du logo (4 caractères max.) |
| `ADMIN_USERNAME` | `admin` | Identifiant de connexion à l'interface d'administration |
| `ADMIN_PASSWORD` | `albert2026` | Mot de passe administrateur (**à modifier impérativement en production**) |
| `SECRET_KEY` | `albert_rag_admin_secret_key_2026` | Clé secrète HMAC-SHA256 pour signer les jetons de session (**à modifier en production**) |
| `ALBERT_API_BASE_URL` | `https://albert.api.etalab.gouv.fr/v1` | URL de base de l'API Albert |
| `ALBERT_API_KEY` | *(vide)* | Clé d'API Albert (Bearer Token) |
| `ALBERT_VISION_MODEL` | `mistral-small-3-2-24b-instruct-2506` | Modèle Vision préféré pour l'analyse des schémas/UML (bascule auto si indisponible) |
| `ALBERT_CHAT_MODEL` | `mistral-small-3-2-24b-instruct-2506` | Modèle Chat préféré pour les synthèses RAG et comparaisons de versions |
| `ALBERT_EMBEDDING_MODEL` | `embeddings-small` | Modèle d'embedding préféré vérifié avant conversion/indexation |
| `ALBERT_RERANK_MODEL` | `bge-reranker-v2-m3` | Modèle Cross-Encoder préféré pour le reranking RAG |
| `IMAGE_BASE_URL` | `/static/images` | Préfixe d'URL inséré dans le Markdown pour les images extraites (ex. `https://rag-admin.domaine.fr/static/images` pour un accès externe depuis Open WebUI) |
| `SHAREPOINT_API_MODE` | `rest` | Mode SharePoint par défaut : `rest` (API REST native sans flux `graph.microsoft.com`) ou `graph` (Microsoft Graph API) |
| `SHAREPOINT_TENANT_ID` | *(vide)* | Tenant ID Microsoft Entra ID |
| `SHAREPOINT_CLIENT_ID` | *(vide)* | Application (client) ID de l'App Registration |
| `SHAREPOINT_CERT_THUMBPRINT` | *(vide)* | Empreinte SHA-1 (hexadécimale) du certificat |
| `SHAREPOINT_CERT_PATH` | *(vide)* | Chemin absolu sur le serveur vers le certificat (`.pem`, `.key`, `.pfx`, `.p12`) |
| `SHAREPOINT_CERT_PASSWORD` | *(vide)* | Mot de passe du certificat si la clé privée est chiffrée |

### 3.3 Démarrage du serveur

#### Sous Windows

```bat
start.bat
```

Ou manuellement depuis `backend/` :

```powershell
cd backend
.\venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

#### Sous Linux (AlmaLinux / Ubuntu / Debian)

```bash
chmod +x start.sh
./start.sh
```

Le script `start.sh` libère le port `8000` si nécessaire, crée le `.venv`, installe `requirements.txt` et lance Uvicorn sur `0.0.0.0:8000`.

#### Accès

- **Interface web** : `http://localhost:8000` ou `http://localhost:8000/admin`
- **Documentation interactive OpenAPI (Swagger)** : `http://localhost:8000/docs`
- **Santé du service** : `http://localhost:8000/api/health`

### 3.4 Déploiement derrière NGINX

Un modèle complet est fourni dans `rag-admin.conf` :

- `client_max_body_size 500M` : autorise l'envoi de documents volumineux.
- `proxy_buffering off` & `proxy_http_version 1.1` : support du streaming temps réel et des WebSockets/SSE.
- `proxy_read_timeout 600s` / `proxy_send_timeout 600s` : timeouts étendus (10 min) pour les conversions multi-pages avec analyse Vision 24B ou les synthèses LLM longues.

---

## 4. Guide d'utilisation de l'interface web

### 4.1 Authentification & Personnalisation

- La connexion s'effectue via l'écran d'authentification (`POST /api/v1/auth/login`) avec `ADMIN_USERNAME` et `ADMIN_PASSWORD`.
- Un jeton signé **HMAC-SHA256** valide **24 heures** est délivré.
- Les paramètres d'identité visuelle (`app_name`, `app_subtitle`, `app_logo_text`) peuvent être modifiés à chaud depuis l'interface et sont persistés dans `backend/storage/app_settings.json`.

### 4.2 Onglet « Collections »

Permet de piloter les collections Albert API et les documents qu'elles contiennent :

- **Filtrage par visibilité** : `private` (par défaut), `public` ou `all`.
- **Création** d'une nouvelle collection (`name`, `description`, `visibility`) ou **liaison manuelle** d'une collection existante via son ID/nom.
- **Consultation des documents** d'une collection (fusion des données distantes Albert API et des métadonnées locales), avec **badge de version applicative** (`App 2027.1`, etc.) affiché à côté du nom de document, **recherche rapide** et **pagination** (`10 / 20 / 50 / 100` documents par page).
- **Actions sur un document** :
  - **Aperçu Markdown** : visualisation du fichier `.md` converti.
  - **Inspection des chunks** : affichage des morceaux vectorisés tels que stockés dans Albert API.
  - **Téléchargement Pack ZIP** : génère une archive `<nom>_pack.zip` contenant le `.md` (avec liens relatifs réécrits vers `images/...`) et le dossier `images/` associé, autonome et portable.
  - **Comparaison de versions** : compare deux documents section par section et tableau par tableau (`difflib`), avec option de synthèse IA des ajouts, suppressions et modifications.
  - **Retraitement (Reprocess)** : relance la conversion `.md` et la ré-indexation d'un document unique ou de toute une collection.
  - **Suppression** : retire le document d'Albert API, nettoie les métadonnées locales et libère son entrée dans l'historique des Watchers pour permettre une ré-ingestion ultérieure.

### 4.3 Onglet « Studio de Conversion (`.md`) »

Le studio intègre en en-tête une **barre de vérification préalable des modèles** (Vision & Embedding) ainsi qu'une modale de **Configuration & Sélection des Modèles Albert API** :
- Permet de choisir parmi les modèles exposés par `GET /v1/models` (cache 5 minutes) les modèles préférés pour les 4 capacités : **Vision**, **Embedding**, **Rerank** et **Chat**.
- La sélection est persistée dans `backend/storage/models_config.json` (`PUT /api/v1/models/config`).
- **Résolution & bascule automatique (fallback)** : avant chaque conversion et chaque indexation, la disponibilité des modèles est vérifiée ; si un modèle configuré est absent ou renvoie une erreur (`400`, `404`, `422` en Vision), le client bascule automatiquement sur le prochain modèle compatible disponible.

Le studio implémente le pipeline de conversion en deux étapes avant indexation :

1. **Conversion & Enrichissement (`POST /api/v1/documents/convert`)**
   - **Vérification préalable** : résout les modèles Vision & Embedding actifs et retourne l'état dans `models_check`.
   - **Formats supportés** : `.pdf`, `.docx`, `.doc`, `.pptx`, `.ppt`, `.xlsx`, `.xls`, `.html`, `.htm`, `.txt`, `.md`.
   - **Métadonnées automatiques** : extraction du titre et de la version depuis le nom de fichier, injection d'un **YAML Front-Matter** (`title`, `document_name`, `version`, `converted_at`, `source_format`, `pages`, `tables_detected`, `target_collection`).
   - **Tags contextuels de section** : chaque section est balisée (`[DOC: ... | VERSION: ... | SECTION: ...]`) afin que chaque chunk conserve son contexte documentaire lors de la recherche vectorielle.
   - **Optimisation des tableaux** : formatage Markdown propre accompagné d'une synthèse structurée des entrées pour éviter les pertes d'exhaustivité dans le RAG.
   - **Extraction d'images & Vision** :
     - Les images extraites sont stockées dans `storage/images/<collection>/<document>/` et servies sous `/static/images/...`.
     - Chaque image est analysée par le modèle Vision résolu d'Albert API (par défaut `mistral-small-3-2-24b-instruct-2506`, avec bascule automatique si indisponible). Si l'image est un véritable diagramme technique (UML, séquence, classe, état, flowchart d'architecture), elle est automatiquement transcrite en bloc **Mermaid.js** valide et assaini ; les captures d'écran ou éléments non-UML sont ignorés pour éviter le bruit.
2. **Édition & Indexation (`POST /api/v1/documents/ingest`)**
   - Vérification préalable des modèles avant envoi vers Albert API.
   - Éditeur Markdown avec aperçu en temps réel avant envoi.
   - Paramètres de découpage configurables : `chunk_size` (défaut `2048`), `chunk_overlap` (défaut `256`) et `preset_separators` (défaut `"markdown"`).

### 4.4 Onglet « Watchers (Surveillance & Synchronisation) »

Service asynchrone démarré automatiquement avec le serveur (jusqu'à **2 conversions en parallèle** via sémaphore pour préserver les quotas Albert API).

#### Sources locales

- Surveille un ou plusieurs répertoires physiques associés chacun à une collection cible.
- Filtrage par motif glob sur le nom de fichier (ex. `*PASRAU*.docx`, `*.pdf`, `*.pptx`) et parcours récursif optionnel.
- Détection automatique des nouveaux fichiers et des modifications (clé `(chemin, taille, mtime)`).

#### Sources SharePoint Online (Lecture seule)

- Strictement en **lecture seule** (requêtes HTTP `GET` uniquement).
- Authentification applicative **Microsoft Entra ID par certificat** (`tenant_id`, `client_id`, `cert_thumbprint`, `cert_path`, `cert_password` optionnel) avec cache de jetons OAuth2.
- Deux modes sélectionnables :
  - `rest` *(recommandé par défaut)* : API REST SharePoint native (`https://<org>.sharepoint.com/.../_api/web/...`), ne nécessite aucun flux réseau vers `graph.microsoft.com`.
  - `graph` : Microsoft Graph API (`https://graph.microsoft.com/v1.0/...`).
- **Configuration globale** réutilisable par tous les watchers (avec possibilité de surcharge par watcher, mémorisation de `test_site_url` et affichage de `cert_thumbprint` pour édition ; seul `cert_password` reste masqué côté API), **test de connexion** et **explorateur de bibliothèques/dossiers** intégrés.
- **Filtrage intelligent par versions & déduplication** :
  - **Version minimale des répertoires (`min_version_folder`)** : permet de ne scanner que les sous-répertoires dont la version numérique est `>=` au seuil indiqué (ex. `2027.0`, `2027.*`, `>=2027.0`, `2027`), en ignorant les dossiers non versionnés (`archive`, `Globale`, fichiers racine) et en parcourant les dossiers retenus de la version la plus récente à la plus ancienne (compatible modes `rest` et `graph`).
  - **Nombre max de versions récentes par document (`max_versions_per_doc`)** : par défaut **`3`** (`0` = illimité, max `50`). Analyse les noms de fichiers versionnés (`_V29.3`, `-v1.2.4`, `_2.1_final`, etc.), déduplique les doublons exacts présents dans plusieurs répertoires de version et écarte les anciennes versions au-delà du Top N.
  - **Anti-rescan inter-répertoires** : maintient une empreinte logique `(nom_normalisé, taille)` des fichiers déjà synchronisés afin d'éviter tout re-téléchargement ou ré-indexation inutile d'un fichier identique présent dans un autre dossier de version.
- Synchronisation planifiée configurable de `1` à `1440` minutes (`sync_interval_minutes`, défaut `15`), téléchargement incrémental dans `storage/sharepoint_sync/` puis conversion `.md` et indexation automatique.

#### Pilotage, Pagination & Annulation d'indexation

- Activation / mise en pause (`toggle`) d'un watcher, scan manuel immédiat (`scan-now`) ou régénération forcée (`force=true`).
- **Version applicative** : extraite automatiquement depuis les dossiers de version (`2027.1`, `v2027.2`, etc.), propagée dans le YAML Front-Matter / en-tête Markdown, dans `documents_meta.json`, et affichée sous forme de badge (`App 2027.1`) directement à côté du nom du document dans l'historique Watchers et dans la modale des documents de collection.
- **Historique paginé & filtrable** (`GET /api/v1/watchers/history/paged`) : filtres par statut (`Tous`, `Traités`, `En cours`, `Annulés`, `Erreurs`), recherche rapide (nom de document, version applicative, collection) et pagination configurable (`10 / 20 / 50 / 100` par page).
- **Annulation d'indexation en cours** :
  - **Unitaire** (`POST /api/v1/watchers/history/{item_id}/cancel`) : bouton **Annuler** sur chaque document en statut `En cours`, qui annule la tâche asynchrone et passe l'élément au statut `Annulé` (sans ré-ingestion automatique au prochain cycle ; relançable via `Regénérer`).
  - **Massive** (`POST /api/v1/watchers/cancel-all`) : bouton **Annuler en cours (N)** permettant d'interrompre immédiatement toutes les indexations actives ainsi que les synchronisations SharePoint en cours.
- Consultation du Markdown généré, relance unitaire (`retry`) ou purge de l'historique.

### 4.5 Onglet « Sandbox RAG & Reranking »

Console de test pour évaluer la qualité documentaire avant mise à disposition dans Open WebUI :

1. **Recherche initiale** via `POST /v1/search` d'Albert API selon la méthode choisie : `hybrid` (sémantique + lexical BM25, par défaut), `semantic` ou `lexical`, avec filtrage optionnel par `document_id` ou nom de document (`document_name_filter`).
2. **Complément / Fallback intelligent** sur les chunks distants ou le découpage par sections des fichiers `.md` locaux si peu de candidats remontent.
3. **Reranking Cross-Encoder** via `POST /v1/rerank` avec le modèle Reranker résolu automatiquement (défaut **`bge-reranker-v2-m3`**) — retourne le top `N` avec scores de pertinence et métadonnées extraites `[DOC | VERSION | SECTION]`.
4. **Synthèse IA ancrée** via le modèle Chat résolu automatiquement (défaut `mistral-small-3-2-24b-instruct-2506`, température `0.1`) restituant exhaustivement les tableaux/listes et citant les sources.

### 4.6 Onglet « Statistiques & Journaux »

- **KPI centrés sur les collections privées** (les collections publiques sont comptabilisées séparément pour ne pas fausser les indicateurs de documents, chunks et formats), avec un cache mémoire de **30 secondes** (rafraîchissement forcé possible via `?refresh=true`).
- **Indicateurs suivis** : nombre de collections, documents indexés, répartition par extension, volume total, nombre de chunks estimés, fichiers `.md` locaux, état des watchers.
- **Métriques de session serveur** : appels Vision 24B, appels Reranker, requêtes Albert API, compteur d'erreurs, date de démarrage du serveur.
- **Consommation par utilisateur / IP** : suivi automatique des requêtes API (hors endpoints de polling/monitoring), incluant le nombre de requêtes totales, d'appels LLM et de requêtes RAG.
- **Journaux temps réel** : historique glissant des 200 derniers événements serveur (`GET /api/v1/logs`).

---

## 5. Conversion par lot en ligne de commande (`batch_convert.py`)

Pour traiter des volumes importants de documents sans passer par l'interface web, utilisez le script `backend/batch_convert.py` :

```bash
cd backend
python batch_convert.py \
  --dir ./storage/uploads \
  --filter "*PASRAU*.docx" \
  --collection "PASRAU" \
  --output ./storage/markdown \
  --recursive \
  --ingest
```

### Options disponibles

| Option | Alias | Défaut | Description |
| :--- | :--- | :--- | :--- |
| `--dir` | `-d` | `storage/uploads` | Répertoire contenant les fichiers sources |
| `--filter` | `-f` | `*` | Filtre glob ou sous-chaîne insensible à la casse (ex. `*.pdf`, `SFD*`) |
| `--collection` | `-c` | `default` | Nom ou ID de la collection Albert cible |
| `--output` | `-o` | `storage/markdown` | Dossier de sortie des fichiers `.md` générés |
| `--recursive` | `-r` | `False` | Parcourt les sous-dossiers récursivement |
| `--ingest` | `-i` | `False` | Indexe automatiquement les fichiers convertis dans Albert API |

---

## 6. Référence de l'API REST

Préfixe API par défaut : `/api/v1`. La spécification OpenAPI interactive est accessible sur `/docs`.

### Système & Personnalisation

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` et `/admin` | Sert l'interface web d'administration |
| `GET` | `/api/health` | État du service, version, disponibilité de la clé Albert API |
| `GET` | `/api/v1/settings` | Lit le branding de l'application (`app_name`, `app_subtitle`, `app_logo_text`) |
| `PUT` | `/api/v1/settings` | Met à jour et persiste le branding de l'application |
| `GET` | `/api/v1/models/check` | Vérifie la disponibilité des modèles Albert API (Vision, Embedding, Rerank, Chat) avec bascule auto (`?refresh=true` optionnel) |
| `PUT` | `/api/v1/models/config` | Enregistre les modèles préférés dans `models_config.json` et retourne le rapport vérifié |
| `GET` | `/api/v1/logs` | Retourne les 200 derniers événements du journal serveur |

### Authentification (`/api/v1/auth`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/api/v1/auth/login` | Authentifie l'administrateur et retourne un jeton HMAC-SHA256 (validité 24h) |
| `GET` | `/api/v1/auth/verify?token=...` | Vérifie la signature et l'expiration d'un jeton |

### Collections (`/api/v1/collections`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/v1/collections/` | Liste les collections (`?visibility=private\|public\|all`) |
| `POST` | `/api/v1/collections/` | Crée une collection dans Albert API et l'enregistre localement |
| `POST` | `/api/v1/collections/link` | Lie manuellement une collection existante par ID ou nom |
| `DELETE` | `/api/v1/collections/{collection_id}` | Supprime une collection dans Albert API et localement |

### Documents & Conversion (`/api/v1/documents`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/v1/documents/` | Liste les documents (filtrable par `?collection_id=...`) |
| `POST` | `/api/v1/documents/convert` | Convertit un fichier uploadé en Markdown enrichi (vérification préalable des modèles + Vision + Mermaid + tableaux) |
| `POST` | `/api/v1/documents/ingest` | Indexe un contenu Markdown dans une collection Albert API |
| `GET` | `/api/v1/documents/{document_id}/markdown` | Récupère le contenu `.md` converti d'un document |
| `GET` | `/api/v1/documents/{document_id}/chunks` | Récupère les chunks vectorisés d'un document dans Albert API |
| `POST` | `/api/v1/documents/compare` | Compare deux versions d'un document (section par section + synthèse IA) |
| `POST` | `/api/v1/documents/download-pack` | Génère un pack `.zip` (`.md` + `images/`) depuis le contenu du studio |
| `GET` | `/api/v1/documents/{document_id}/download-pack` | Génère un pack `.zip` pour un document déjà indexé |
| `POST` | `/api/v1/documents/{document_id}/reprocess` | Relance la conversion et ré-indexation d'un document |
| `POST` | `/api/v1/documents/collection/{collection_id}/reprocess` | Relance la conversion et ré-indexation de toute une collection |
| `DELETE` | `/api/v1/documents/{document_id}` | Supprime un document et nettoie l'historique Watcher associé |

### Sandbox RAG & Reranking (`/api/v1/rag`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/api/v1/rag/rerank` | Recherche (`/v1/search`), reranking (`bge-reranker-v2-m3`) et synthèse IA optionnelle |
| `POST` | `/api/v1/rag/test-query` | Console de test RAG complète retournant extraits, scores, citations et réponse générée |

### Watchers & Historique (`/api/v1/watchers`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/v1/watchers/` | Liste les watchers configurés et leurs statistiques |
| `GET` | `/api/v1/watchers/stats` | Statistiques globales des watchers |
| `GET` | `/api/v1/watchers/live` | État complet temps réel (watchers + stats + historique) en un seul appel |
| `POST` | `/api/v1/watchers/` | Crée ou met à jour un watcher (`local` ou `sharepoint`) |
| `PUT` | `/api/v1/watchers/{watcher_id}` | Met à jour un watcher |
| `POST` | `/api/v1/watchers/{watcher_id}/toggle` | Active ou met en pause un watcher |
| `DELETE` | `/api/v1/watchers/{watcher_id}` | Supprime un watcher |
| `POST` | `/api/v1/watchers/scan-now` | Lance un scan immédiat (`?force=true`, `?watcher_id=...`, `?collection_id=...`) |
| `POST` | `/api/v1/watchers/{watcher_id}/rescan` | Force la re-conversion/ré-indexation d'un watcher spécifique |
| `POST` | `/api/v1/watchers/{watcher_id}/sync` | Déclenche une synchronisation SharePoint immédiate pour un watcher |
| `POST` | `/api/v1/watchers/cancel-all` | Annule massivement toutes les indexations en cours et synchronisations SharePoint actives (`?watcher_id=...&collection_id=...`) |
| `GET` | `/api/v1/watchers/history` | Journal de suivi des fichiers détectés (`?status=...&collection_id=...&limit=...`) |
| `GET` | `/api/v1/watchers/history/paged` | Historique paginé et filtrable (`?status=...&collection_id=...&search=...&page=1&page_size=20`) |
| `GET` | `/api/v1/watchers/history/{item_id}/markdown` | Récupère le `.md` généré pour une entrée d'historique |
| `POST` | `/api/v1/watchers/history/{item_id}/cancel` | Annule l'indexation en cours d'un document spécifique |
| `POST` | `/api/v1/watchers/history/{item_id}/retry` | Relance la conversion et l'indexation d'un fichier en erreur, annulé ou existant |
| `DELETE` | `/api/v1/watchers/history/{item_id}` | Supprime une entrée d'historique (permet son re-scan) |
| `DELETE` | `/api/v1/watchers/history` | Purge l'intégralité de l'historique d'ingestion |

### SharePoint Online (`/api/v1/sharepoint`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/v1/sharepoint/config` | Lit la configuration globale SharePoint (secrets masqués) |
| `PUT` | `/api/v1/sharepoint/config` | Enregistre la configuration globale SharePoint |
| `POST` | `/api/v1/sharepoint/test` | Teste l'authentification Entra ID et l'accès en lecture seule au site |
| `POST` | `/api/v1/sharepoint/browse` | Liste les bibliothèques (drives), sous-dossiers et fichiers d'un site |

### Statistiques (`/api/v1/stats`)

| Méthode | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/v1/stats` ou `/api/v1/stats/overview` | Tableau de bord consolidé (`?refresh=true` pour ignorer le cache 30s) |

---

## 7. Intégration avec Open WebUI

- Les collections et documents Markdown indexés via cet outil dans Albert API sont immédiatement disponibles dans **Open WebUI** dès lors qu'Open WebUI est connecté à la même instance Albert API (`https://albert.api.etalab.gouv.fr/v1`).
- Pour que les **images extraites** des documents Word/PDF/PowerPoint s'affichent correctement dans les réponses Open WebUI, configurez `IMAGE_BASE_URL` dans `backend/.env` avec l'URL publique/interne accessible par les navigateurs des utilisateurs (ex. `https://rag-admin.ia-gip-mds.riva/static/images`).

---

## 8. Sécurité & Bonnes pratiques

- **Identifiants & clé secrète** : remplacez impérativement `ADMIN_PASSWORD` et `SECRET_KEY` dans `backend/.env` avant toute mise en production.
- **Protection des secrets** : ne commitez jamais `backend/.env`, `storage/sharepoint_config.json`, ni les certificats privés (`.pem`, `.pfx`, `.p12`).
- **Principe du moindre privilège SharePoint** : l'application n'effectue que des opérations `GET` en lecture seule sur SharePoint Online ; n'accordez que les permissions de lecture nécessaires sur l'App Registration Entra ID (`Sites.Selected` ou `Sites.Read.All`).
- **Reverse proxy** : en production, exposez l'application en HTTPS derrière NGINX (voir `rag-admin.conf`) et restreignez si besoin les origines CORS dans `backend/app/main.py`.
