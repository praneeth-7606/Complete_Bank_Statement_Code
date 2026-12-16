import os
import sys
from pathlib import Path

# Make the test suite runnable out of the box (no real credentials needed):
# settings validation requires MONGO_URI/SECRET_KEY and app import builds the
# RAG pipeline, which needs at least one configured LLM provider key.
os.environ.setdefault("MONGO_URI", "mongodb://localhost:27017/evaluation")
os.environ.setdefault("MONGO_MOCK", "true")
os.environ.setdefault("SECRET_KEY", "test-only-secret-key-not-for-production-123456")
os.environ.setdefault("RUN_EMBEDDED_WORKER", "false")
for _key in ("GEMINI_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY"):
    os.environ.setdefault(_key, "test-dummy-key")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
