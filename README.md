# VERTEX DOCS

React + TypeScript + Vite frontend; FastAPI backend. **Chat, RAG, embeddings, OCR and speech run offline on your
own computer**: no OpenAI or Anthropic API is used. The Language Bridge can optionally translate through Gemini
and MyMemory, then falls back to the local engines (see below).

## Local AI stack

| Part | Model / tool | Runs in | Needed for |
|---|---|---|---|
| Chat + answers | Qwen 2.5 3B (`qwen2.5:3b`) | Ollama | Assistant chat, RAG answers, summaries |
| Embeddings | BGE-M3 (`bge-m3`) | Ollama | Multilingual document search (e.g. Tamil question on an English PDF) |
| Language Bridge | Gemini API (up to 3 keys, key 1 → 2 → 3) | Internet | Primary translator; falls back to MyMemory when enabled, then the engines below |
| Translation | IndicTrans2 en↔Indic 200M | WSL (Linux) service on port 7861 | Tamil, Hindi, Telugu, Malayalam, Kannada, Bengali, Marathi, Gujarati, Punjabi, Odia, Assamese answers; Tanglish (IndicTrans2 Tamil + transliteration) |
| OCR | Tesseract | Windows | Scanned PDFs and images |
| Voice input (optional) | faster-whisper `small` | backend | Microphone button |

Indian-language → English uses the local Qwen model (no IndicTrans2 indic→en checkpoint is installed). If IndicTrans2
is not running, the chat still works and Qwen answers in the chosen language directly, with a visible warning.
Model status is shown in the assistant header and at `http://127.0.0.1:8000/api/models/health?deep=true`.

### Language Bridge: Gemini (3-key fallback)

The Language Bridge tries Gemini first when it is enabled. Add up to three API keys to `backend/.env`:

```ini
GEMINI_ENABLED=true
GEMINI_API_KEYS=key-one,key-two,key-three
GEMINI_MODEL=gemini-3.5-flash-lite
```

Every request uses key 1, then key 2, then key 3 when a key hits its quota, is revoked or is rate-limited. If all
keys fail, the Language Bridge automatically continues with the local engines (IndicTrans2 when running, otherwise
Qwen). Set `GEMINI_ENABLED=false` to keep translation fully local. MyMemory is still available as an optional
second cloud provider (`MYMEMORY_ENABLED=true`, disabled by default). `GET /api/translation/diagnostics` shows the
provider order and how many keys are configured (never the keys themselves).

## Features
- Vertex Assistant: streaming chat with stop, copy, regenerate and listen; persistent chat history (new / rename / delete) stored in SQLite.
- Document Q&A (RAG): PDF, scanned PDF, DOCX, TXT/MD, CSV, PPTX, XLSX, PNG/JPG → text + OCR → page-aware chunks → BGE-M3 → retrieval → Qwen answer with **[n] citations** (file + page/slide/sheet). Questions the documents do not answer are refused instead of guessed. Multiple documents per chat, duplicate detection, re-index and remove.
- Tables: spreadsheet rows/columns and PDF/DOCX/PPTX tables are kept; totals, averages, max/min and per-group sums are computed from the real data.
- 12 languages + Tanglish with auto-detection; slash commands `/summarize`, `/translate <language>`, `/convert <format>`, `/clear`; file conversion (PDF, DOCX, TXT, PPTX, XLSX, PNG).
- **Assistant window**: macOS-style window (drag, resize, minimize/maximize), history drawer on mobile, `/command` autocomplete and suggestion chips.
- **Conversion from chat**: DOCX ↔ PDF, TXT → PDF, PPTX/XLSX and image conversions, with Indian-language fonts bundled for PDF output; results are saved in the chat history.
- **Auth & admin**: persistent signup/login (local accounts, JWT, optional Supabase Auth), per-user isolation, admin dashboard (`/api/admin/stats`, `/api/admin/activity`), document history, sharing links and notifications.
- **PDF toolkit & studio**: info, merge, split, rotate, organize/remove/extract pages, protect/unlock, compress, watermark, crop, page/Bates numbering, flatten, repair, compare, forms, signatures, annotations and metadata; 72-tool catalogue with availability labeled.
- **Templates & themes**: six editable PDF templates (resume with photo, cover letter, business letter, meeting notes, proposal, invoice); Forest, Rose, Graphite, Cocoa, Amber and Ocean themes in light/dark; six companion characters.

## First-time setup (Windows, PowerShell)

Install these first:
1. **Python 3.11** (python.org, tick "Add to PATH") and **Node.js 20 LTS**.
2. **Ollama**: https://ollama.com/download
3. **Tesseract OCR**: `winget install UB-Mannheim.TesseractOCR`
4. **WSL with Ubuntu** (for IndicTrans2): `wsl --install -d Ubuntu-22.04`, reboot, create the Linux user, then inside Ubuntu run `sudo apt update && sudo apt install -y python3-venv python3-pip`.

Then, from the project folder:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 -WithIndicTrans2 -WithOcrLanguages
```

This creates `backend\.venv`, installs Python and npm packages, writes `backend\.env` (with a new random `SECRET_KEY`) and
`frontend\.env`, pulls `qwen2.5:3b` and `bge-m3` into Ollama, installs Tesseract language data, and sets up IndicTrans2 in
WSL (downloads the ~1 GB model once). Anything already installed is skipped. Add `-WithSpeech` for offline voice input.
Downloads only happen during setup; at run time every model is loaded from disk.

## Start

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

or double-click `run-all.bat`. It starts Ollama (if needed), IndicTrans2 in WSL, the backend (http://127.0.0.1:8000,
API docs at `/docs`) and the frontend (http://localhost:5173) in separate windows. Single parts:
`scripts\start.ps1 -Only backend|frontend|indictrans|ollama`, or `start-backend.bat`, `start-frontend.bat`, `start-indictrans.bat`.

Configuration lives in `backend\.env` (see `backend\.env.example`: models, RAG chunk size / top-k / score threshold,
IndicTrans2 URL, OCR, Whisper). `frontend\.env` keeps `VITE_OFFLINE_MODE=true` so the app never contacts Supabase or
browser cloud speech services. Never commit `.env` files, `backend\vertex_docs.db` or `backend\storage` (they are git-ignored).

## OCR languages
`setup.ps1 -WithOcrLanguages` (or `.\backend\scripts\install_ocr_languages.ps1`) installs Tesseract data for English and the
Indian languages under `%LOCALAPPDATA%\VertexOCR\tessdata`. The OCR language picker only shows models the backend detects.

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

This app currently uses its own JWT authentication and connects to Postgres from the backend. It does **not** need the Supabase project URL, publishable/anon key, or secret/service-role key. Never put a database password or service-role/secret key in the frontend. The database connection stores document metadata; uploaded document files remain in the backend's local `backend/storage` folder, so a deployed backend also needs persistent file storage or a separate Supabase Storage integration.

See [Supabase's Postgres connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres) for connection modes and connection-string details.

## Tests
The tests are hermetic (they never call Ollama or IndicTrans2). Run them with:
```powershell
cd backend
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

## Important
These are original Vertex Docs templates, not downloaded Canva assets. Translation produces translated text, not a layout-preserving replacement PDF. Voice input uses the local Whisper model; "Listen" uses only voices installed on the device (add Indian-language voices in Windows Settings → Time & language → Speech). This does not claim all 72 processing tools are production-complete; unavailable catalog tools remain marked as requiring an engine. See [docs/FEATURE_STATUS.md](docs/FEATURE_STATUS.md).
