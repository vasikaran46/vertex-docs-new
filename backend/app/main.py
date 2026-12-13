import os
from pathlib import Path
from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
if not os.getenv("VERTEX_IGNORE_ENV_FILE"):
    load_dotenv(dotenv_path=ENV_FILE, override=True)

# Strict offline mode: no library may reach the Hugging Face Hub or other model hubs.
for _offline_flag in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE"):
    os.environ.setdefault(_offline_flag, "1")

print("Vertex Docs .env path:", ENV_FILE)
print("Vertex Docs local chat model:", os.getenv("OLLAMA_MODEL") or os.getenv("LLM_MODEL"))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .database import Base, engine, ensure_local_schema
from . import models
from .routers import auth, settings, documents, pdf, ai, templates, admin, notifications, history, sharing, annotations, signatures, export, translation, models_health, local_ai
from .chatbot.routes import router as chatbot_router


# Create legacy/application tables as before, but let Alembic own the new
# activity log table so startup cannot silently modify an existing database.
Base.metadata.create_all(
    bind=engine,
    tables=[table for table in Base.metadata.sorted_tables if table.name != "activity_logs"],
)
ensure_local_schema()


# Initialize FastAPI
app = FastAPI(
    title="Vertex Docs API",
    version="1.0.0"
)


# Allow frontend development origins
allowed_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
]


# Include additional origins configured in .env
env_origins = os.getenv("CORS_ORIGINS", "")

if env_origins:
    allowed_origins.extend(
        origin.strip()
        for origin in env_origins.split(",")
        if origin.strip()
    )



# Allow frontend development origins
allowed_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
    "https://vertex1-frontend.vercel.app",
]

# Include additional origins configured in .env
env_origins = os.getenv("CORS_ORIGINS", "")

if env_origins:
    allowed_origins.extend(
        origin.strip().rstrip("/")
        for origin in env_origins.split(",")
        if origin.strip()
    )

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(set(allowed_origins)),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Register API routers
for router in (
    auth.router,
    settings.router,
    documents.router,  
    pdf.router,
    ai.router,
    templates.router,
    admin.router,
    notifications.router,
    history.router,
    sharing.router,
    annotations.router,
    signatures.router,
    export.router,
    translation.router,
    models_health.router,
    local_ai.router,
    chatbot_router,
):
    app.include_router(router)


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "service": "Vertex Docs API"
    }
    
