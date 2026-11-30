import os

# Tests run offline: never read a developer's local .env, and drop keys a pytest .env plugin may have loaded.
os.environ["JODI_NO_DOTENV"] = "1"
for key in list(os.environ):
    if key.startswith(("SARVAM_", "DEMO_")) or key in {"TOOL_SHARED_SECRET", "PUBLIC_BASE_URL"}:
        del os.environ[key]
