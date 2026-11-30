"""Runtime settings.

Values come from process environment variables, optionally loaded from a
`.env` file in the project root or in `backend/`. Settings are read lazily so
tests can change them with `monkeypatch.setenv`.
"""
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"

try:  # python-dotenv is optional; real environment variables always win.
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
    load_dotenv(BACKEND / ".env", override=False)
except ImportError:  # pragma: no cover
    pass


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    """Lazy settings: every property reads the environment when accessed."""

    @property
    def database_url(self) -> str:
        return os.getenv("DATABASE_URL", f"sqlite:///{(BACKEND / 'infrasight.db').as_posix()}")

    @property
    def cors_origins(self) -> list[str]:
        return os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")

    # --- Ollama / LLM -----------------------------------------------------
    @property
    def ollama_url(self) -> str:
        return os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")

    @property
    def vision_model(self) -> str:
        return os.getenv("QWEN_MODEL", "qwen3-vl:4b-instruct")

    @property
    def text_model(self) -> str:
        return os.getenv("TEXT_MODEL", "qwen3:4b-instruct-2507-q4_K_M")

    @property
    def num_ctx(self) -> int:
        return int(os.getenv("OLLAMA_NUM_CTX", "8192"))

    @property
    def num_predict(self) -> int:
        return int(os.getenv("OLLAMA_NUM_PREDICT", "2048"))

    @property
    def llm_timeout(self) -> float:
        return float(os.getenv("OLLAMA_TIMEOUT", "600"))

    @property
    def keep_alive(self) -> str:
        return os.getenv("OLLAMA_KEEP_ALIVE", "30m")

    @property
    def image_max_side(self) -> int:
        return int(os.getenv("IMAGE_MAX_SIDE", "1600"))

    # --- Documents / OCR --------------------------------------------------
    @property
    def upload_dir(self) -> Path:
        return Path(os.getenv("UPLOAD_DIR", str(BACKEND / "uploads")))

    # --- Notifications ----------------------------------------------------
    @property
    def reminder_hour(self) -> int | None:
        """Hour of the day (local time) after which engineers without a day report get a reminder; "off" disables."""
        value = os.getenv("REMINDER_HOUR", "18").strip().lower()
        return None if value in ("", "off", "none", "false") else int(value)

    @property
    def ocr_enabled(self) -> bool:
        return _bool("OCR_ENABLED", True)

    @property
    def max_text_chunk_chars(self) -> int:
        return int(os.getenv("MAX_TEXT_CHUNK_CHARS", "6000"))

    @property
    def max_chunks(self) -> int:
        return int(os.getenv("MAX_CHUNKS", "8"))

    # --- Detailed Project Reports ------------------------------------------
    # A dense BOQ section lists many items, and every item is a JSON object in the answer: smaller sections and a
    # larger output budget keep each answer complete (measured: 6,000-character NHIDCL sections were cut off at 2,048).
    @property
    def dpr_chunk_chars(self) -> int:
        return int(os.getenv("DPR_CHUNK_CHARS", "3500"))

    @property
    def dpr_max_chunks(self) -> int:
        return int(os.getenv("DPR_MAX_CHUNKS", "12"))

    @property
    def dpr_num_predict(self) -> int:
        return int(os.getenv("DPR_NUM_PREDICT", "4096"))

    @property
    def dpr_timeout(self) -> float:
        return float(os.getenv("DPR_TIMEOUT", "1200"))

    # --- Matching ----------------------------------------------------------
    @property
    def matcher_backend(self) -> str:
        """auto | sentence-transformers | ollama | lexical"""
        return os.getenv("MATCHER_BACKEND", "auto").lower()

    @property
    def matcher_model(self) -> str:
        return os.getenv("MATCHER_MODEL", "sentence-transformers/all-MiniLM-L6-v2")

    @property
    def ollama_embed_model(self) -> str:
        return os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")

    @property
    def match_high(self) -> float:
        return float(os.getenv("MATCH_HIGH_CONFIDENCE", "0.80"))

    @property
    def match_low(self) -> float:
        return float(os.getenv("MATCH_LOW_CONFIDENCE", "0.40"))

    # --- Auth ---------------------------------------------------------------
    @property
    def auth_enabled(self) -> bool:
        return _bool("AUTH_ENABLED", True)

    @property
    def jwt_secret(self) -> str:
        value = os.getenv("JWT_SECRET")
        if value:
            return value
        path = BACKEND / ".secret_key"
        if not path.exists():
            path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
        return path.read_text(encoding="utf-8").strip()

    @property
    def token_hours(self) -> int:
        return int(os.getenv("TOKEN_HOURS", "12"))

    @property
    def demo_mode(self) -> bool:
        """Demo accounts are shown on the sign-in page and their passwords work. Switch off on a public server."""
        return _bool("DEMO_MODE", True)

    @property
    def admin_password(self) -> str | None:
        """On a server without demo mode: the admin's password replaces the demo one at start (only while it is unchanged)."""
        return os.getenv("ADMIN_PASSWORD") or None

    # --- ML -----------------------------------------------------------------
    @property
    def model_dir(self) -> Path:
        return Path(os.getenv("MODEL_DIR", str(ROOT / "ml" / "models")))

    # --- Hosted setup: the website in the cloud, the AI on a laptop ---------
    @property
    def ai_worker(self) -> str:
        """local: AI jobs run inside this server (one computer). remote: they wait for the AI reader (app.worker)
        on another computer, which takes them over HTTPS."""
        value = os.getenv("AI_WORKER", "local").strip().lower()
        return value if value in ("local", "remote") else "local"

    @property
    def worker_key(self) -> str | None:
        return os.getenv("WORKER_KEY") or None

    @property
    def worker_stale_s(self) -> int:
        """A job the AI reader took but stopped reporting on for this long goes back to the queue."""
        return int(os.getenv("WORKER_STALE_S", "900"))

    @property
    def file_store(self) -> str:
        """disk: uploads and photos under UPLOAD_DIR. db: inside the database (hosts whose disk is wiped on restart)."""
        return "db" if os.getenv("FILE_STORE", "disk").strip().lower() == "db" else "disk"

    @property
    def static_dir(self) -> Path | None:
        """The built frontend (frontend/dist), served by the API on a server; empty = not served."""
        value = os.getenv("STATIC_DIR")
        return Path(value) if value else None


settings = Settings()
