# VERTEX DOCS — Full-stack Document & AI Workspace

React + TypeScript + Vite frontend; FastAPI + SQLAlchemy backend (`SQLite` locally, `PostgreSQL` / Supabase in production).

## Included

### Core Workspace, Auth & Admin
- **Authentication & Privacy**: Persistent signup/login, JWT-protected API, Supabase Auth compatibility, owner-scoped document access, and profile preferences. Multiple accounts can run on one device with strict per-user isolation.
- **Admin Dashboard**: Operational stats (`/api/admin/stats`), user management, recent activity logs (`/api/admin/activity`), collapsible PDF operations breakdown, and PDF operation duration tracking (`duration_ms`).
- **Document Management & History**: Upload/list/download/delete, searchable and type-filtered document history, shareable links (`/api/sharing`), and notifications.
- **Themes & Companions**: Forest, Rose, Graphite, Cocoa, Amber, and Ocean palettes in Soft Light/Dark modes; saved language and six character companion choices (`Robo`, `Nova`, `Finn`, `Milo`, `Pip`, `Wiz`).

### Vertex Assistant (Floating Chatbot)
- **macOS-style Window & Controls**: Genie-style fold/unfold animation from the floating button, header drag (mouse & touch), corner resize grip, traffic-light controls (close/minimize/maximize), dim scrim overlay, background scroll lock, and responsive mobile history drawer.
- **Persistent Chat History**: Full SQLite/PostgreSQL session persistence via JWT-protected `/api/chat/sessions` endpoints (`ChatSession` and `ChatMessage`), surviving refreshes, pop-up toggling, and re-login with per-user isolation.
- **Document-Aware Chat & Tools**: Attach files (`PDF`, `DOCX`, `TXT`, `MD`, `PPTX`, `XLSX`, `PNG`, `JPG`, `WebP` with OCR fallback) or pick from workspace documents, run `/summarize` (map-reduce for long files), convert attached documents (`DOCX ↔ PDF`, `TXT → PDF`, image conversions), and use `/command` autocomplete, quick suggestion chips, SSE streaming with Stop/Regenerate/Copy/Listen, and browser voice input/playback.

### Local AI, Ollama & RAG (`origin/main`)
- **RAG with BGE-M3 Embeddings** (`backend/app/rag_service.py`): Uploaded documents are automatically chunked and indexed into `document_chunks` using Ollama `bge-m3:latest` embeddings (and cleaned up on delete), enabling semantic vector retrieval (with lexical fallback) for document Q&A.
- **Multi-Provider LLM Config** (`backend/app/chatbot/config.py`): Supports **Local Ollama** (`OLLAMA_BASE_URL`, `OLLAMA_MODEL=qwen2.5:3b`, `OLLAMA_EMBEDDING_MODEL=bge-m3:latest`), **OpenRouter**, **Groq**, **Gemini**, and generic OpenAI-compatible endpoints.
- **Local Ollama Service & Endpoints** (`backend/app/ollama_service.py`, `backend/app/routers/local_ai.py`, `frontend/src/api/localAI.ts`): Helpers and `/api/local-ai` endpoints (`/health`, `/summarize`, `/ask`, `/translate-tanglish`) wired for `qwen2.5:3b`, `bge-m3:latest`, and `bharat-tanglish:latest`.

### PDF Tools, OCR, Translation & Templates
- **PDF Toolkit & Studio**: Working PDF info, merge, split (range, bookmarks, half, size, text), rotate, remove/extract/organize pages, scan-to-PDF, protect/unlock, compress, watermark, crop, page numbering, Bates numbering, flatten, repair, compare, form filling, signatures, annotations, metadata/bookmarks editing, and 72-tool catalog with backend availability clearly labeled.
- **AI Documents, Translation & Humanizer**: Summarize workspace files, ask RAG-grounded questions, generate questions, humanize text, and translate into 12 languages plus Tanglish via the configurable translation provider chain (`google`, `indictrans`, `argos`, `google_free`, `llm` — see [docs/TRANSLATION.md](docs/TRANSLATION.md)).
- **OCR**: Tesseract-backed OCR for scanned PDFs and images with 12 installable higher-accuracy language models.
- **Six Editable PDF Templates**: Resume (with optional photo), cover letter, business letter, meeting notes, proposal, and invoice with live preview and layout/color options.

## Quick Start (Windows Batch Launchers)
From the repository root, you can launch both servers with:
```powershell
.\run-all.bat
```
Or start them individually using `start-backend.bat` and `start-frontend.bat`.

## Run backend (PowerShell)
```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload --reload-dir app --port 8000
```
API docs: http://localhost:8000/docs

### Configure AI Provider (`backend/.env`)
- **Local Ollama (default in `backend/.env.example`)**:
  Install [Ollama](https://ollama.com/) and pull the default chat and embedding models:
  ```powershell
  ollama pull qwen2.5:3b
  ollama pull bge-m3:latest
  # Optional for Tanglish local translation endpoint:
  # ollama pull bharat-tanglish:latest
  ```
  Ensure `OLLAMA_BASE_URL=http://localhost:11434`, `LLM_PROVIDER=ollama`, `LLM_BASE_URL=http://localhost:11434/v1`, and `LLM_MODEL=qwen2.5:3b` are set in `backend/.env`.
- **Cloud Providers (optional)**:
  Set `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`, or `LLM_API_KEY` alongside `LLM_BASE_URL` and `LLM_MODEL` in `backend/.env`.

SQLite (`vertex_docs.db` in `backend/`) is used locally by default. PostgreSQL can be configured via `DATABASE_URL`.

## Run frontend
```powershell
cd frontend
npm install
Copy-Item .env.example .env
npm run dev
```
Open http://localhost:5173

## Enable OCR languages (Windows)
OCR requires Tesseract. Install it and the 12 higher-accuracy language models, then restart the backend:
```powershell
winget install UB-Mannheim.TesseractOCR
.\backend\scripts\install_ocr_languages.ps1
```
The installer places language data under `%LOCALAPPDATA%\VertexOCR\tessdata`. The OCR language picker only shows models detected by the backend.

## Connect the backend to Supabase Postgres

The backend uses SQLAlchemy, so use Supabase's PostgreSQL connection URI. The `psycopg` driver is included in `backend/requirements.txt`; no Supabase client SDK or Supabase API key is required for this database connection.

1. Create a Supabase project and set or note its **database password**.
2. In the Supabase Dashboard, open **Connect** and copy the **Session pooler** connection URI. The backend is a long-running FastAPI service, so use the session pooler (or direct connection if your host supports IPv6). The copied URI provides the correct username, host, port, and database name for your project.
3. Copy `backend/.env.example` to `backend/.env` if you have not already, then replace `DATABASE_URL` with the copied URI. Keep `?sslmode=require` in the connection string. The backend accepts Supabase's `postgresql://` URI format and routes it through psycopg.
4. From `backend`, install the requirements and start/restart the API:

   ```powershell
   pip install -r requirements.txt
   uvicorn app.main:app --reload --reload-dir app --port 8000
   ```

The API creates missing tables from its SQLAlchemy models when it starts. This does not migrate existing SQLite data into Supabase; export/import that data separately if you need to retain it.

### Supabase values you need

- **Database connection URI** from **Connect → Session pooler**. It includes the database username, pooler host, port, and database name.
- **Database password** for the Supabase project's Postgres database. This is the value used in the URI in place of `[YOUR-PASSWORD]`; reset it in the Supabase project settings if you do not know it. URL-encode reserved characters in the password before inserting it into the URI.

This app currently uses its own JWT authentication (with optional Supabase Auth token verification) and connects to Postgres from the backend. Never put a database password or service-role/secret key in the frontend. The database connection stores document metadata; uploaded document files remain in the backend's local `backend/storage` folder, so a deployed backend also needs persistent file storage or a separate Supabase Storage integration.

See [Supabase's Postgres connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres) for connection modes and connection-string details.

## Deployment (Render)
See [render.yaml](render.yaml) and [docs/TRANSLATION.md](docs/TRANSLATION.md) for the Render Web Service (`backend`) and Static Site (`frontend`) configuration.

## Tests & Verification
Run the backend API tests:
```powershell
cd backend
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```
Run the frontend type check & production build:
```powershell
cd frontend
npm run build
```

## Documentation & Important Notes
- [docs/FEATURE_STATUS.md](docs/FEATURE_STATUS.md) — Current feature status & chat persistence endpoints
- [docs/TRANSLATION.md](docs/TRANSLATION.md) — Translation provider chain, Humanizer, and Render deployment
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — System architecture overview

These are original Vertex Docs templates, not downloaded Canva assets. Translation produces translated text, not a layout-preserving replacement PDF. Speech uses built-in browser/OS speech support rather than a hosted voice service. This does not claim all 72 processing tools are production-complete; unavailable catalog tools remain marked as requiring an engine.
