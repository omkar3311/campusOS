"""
CampusOS Root Entry Point
Starts the unified CampusOS Platform (FastAPI web platform + mounted sub-agents).

Usage:
    python main.py
    # or
    uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

import sys
import os
from pathlib import Path

# Setup paths so website and all agents are importable.
# Insert WEBSITE_DIR first, then ROOT_DIR at index 0 so root modules win.
ROOT_DIR = Path(__file__).resolve().parent
WEBSITE_DIR = ROOT_DIR / "website"

if str(WEBSITE_DIR) not in sys.path:
    sys.path.insert(0, str(WEBSITE_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from shared_models import (
    get_shared_embedding_model,
    get_shared_cross_encoder_model,
)

# Warm up shared models once at startup so all agents reuse the same instances.
SHARED_EMBEDDING_MODEL = get_shared_embedding_model()
SHARED_CROSS_ENCODER_MODEL = get_shared_cross_encoder_model()


# Expose the FastAPI application instance for ASGI servers (e.g., uvicorn main:app)
try:
    from website.main import app  # noqa: F401
except ImportError as err:
    print(f"❌ Failed to import CampusOS website application: {err}")
    print("💡 Ensure dependencies are installed: pip install -r website/requirements.txt")
    raise err


if __name__ == "__main__":
    try:
        import uvicorn
    except ImportError:
        print("❌ 'uvicorn' is not installed in the current Python environment.")
        print("💡 Activate your virtual environment first:")
        print("     source website/.venv/bin/activate  # On Linux/macOS")
        print("     website\\.venv\\Scripts\\activate    # On Windows")
        print("   Or run using the virtual environment directly:")
        print("     ./website/.venv/bin/python main.py")
        sys.exit(1)

    port = int(os.getenv("PORT", "8000"))
    host = os.getenv("HOST", "0.0.0.0")
    reload_enabled = os.getenv("RELOAD", "false").strip().lower() in {"1", "true", "yes"}

    print("=" * 60)
    print("🎓 Starting CampusOS Platform from Root")
    print(f"   🌐 Server: http://{host}:{port}")
    print("   ❤️  Health: /health | Readiness: /ready")
    print("   📚 Study Agent: /agent/study")
    print("   💼 Resume Agent: /agent/career")
    print("   📊 Attendance Agent: /agent/attendance")
    print("   💬 Campus Helpdesk: /agent/campus")
    print("=" * 60)

    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=reload_enabled,
        workers=1,
    )
