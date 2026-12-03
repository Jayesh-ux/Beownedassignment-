import os
import pytest

@pytest.fixture(autouse=True)
def _isolate_globals(monkeypatch):
    # Clear env vars that can leak across tests
    for k in ["DEMO_SELF_CHAT", "DEMO_SELLER_MODE"]:
        monkeypatch.delenv(k, raising=False)
    # Reset cached settings
    try:
        from app.config import get_settings
        get_settings.cache_clear()
    except Exception:
        pass
    # Reset module-level stores
    try:
        import app.main as mainmod
        if hasattr(mainmod, "_SENDER_LOCKS"):
            mainmod._SENDER_LOCKS.clear()
        if hasattr(mainmod, "_WAAKG_HEALTH_CACHE"):
            mainmod._WAAKG_HEALTH_CACHE.clear()
            mainmod._WAAKG_HEALTH_CACHE.update({"ts": 0.0, "value": None})
    except Exception:
        pass
    yield
    try:
        from app.config import get_settings
        get_settings.cache_clear()
    except Exception:
        pass
    try:
        import app.main as mainmod
        if hasattr(mainmod, "_SENDER_LOCKS"):
            mainmod._SENDER_LOCKS.clear()
    except Exception:
        pass
