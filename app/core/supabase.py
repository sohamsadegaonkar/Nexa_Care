from functools import lru_cache
from supabase import create_client, Client
from app.core.config import get_supabase_config
from app.core.azure_staging_phone_auth import azure_only_selected


# [FINDING #11 FIX]: Cache the Supabase client to prevent connection churn.
# This ensures only one client instance exists per worker process.
@lru_cache()
def _get_legacy_supabase_client() -> Client:
    """Returns a singleton Supabase client instance."""
    cfg = get_supabase_config()
    return create_client(cfg.url, cfg.key)

def get_supabase_client() -> Client:
    """Keep legacy data and Auth clients unreachable in the Azure-only lane."""
    if azure_only_selected():
        raise RuntimeError("AZURE_STAGING_LEGACY_SUPABASE_DISABLED")
    return _get_legacy_supabase_client()
