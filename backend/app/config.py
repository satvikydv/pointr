from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    gemini_model: str = "gemini-3.1-flash-lite"
    gemini_api_key: str = ""
    marker_mode: str = "burned_in" # "burned_in" | "coords_only"
    image_max_long_edge: int = 2048
    request_timeout_secs: int = 20
    redis_url: str = "redis://localhost:6379/0"
    # Container-side path the filesystem MCP server is scoped to (see
    # docker-compose.yml's worker volume mount). Empty = not configured, the
    # agent's needs_filesystem path answers with a clear "not set up" message
    # instead of trying to spawn a server against a path that doesn't exist.
    pointr_fs_root: str = ""
    # Tavily's own remote-hosted MCP server key — a single project-owned key,
    # not per-user like the GitHub token, so it lives in .env like the Gemini
    # key rather than being entered in Settings.
    tavily_api_key: str = ""
    # Shared secret the desktop client sends on every request once this is
    # set — deterrent against random scraping on a publicly-reachable,
    # quota-metered backend. Empty (local dev) = gate is a no-op.
    pointr_client_key: str = ""
    # Per-IP cap on the expensive (Gemini/Tavily-calling) endpoints only —
    # protects the server's own CPU/Celery capacity from bombardment,
    # independent of BYOK (which only removes the API-quota-cost risk, not
    # a plain request flood). Cheap polling endpoints aren't gated by this.
    rate_limit_per_minute: int = 30
    # Explain walkthroughs ask the model for as little thinking / reasoning as
    # it allows. Nearly all of their wait is the time before the first token
    # (step 1 is complete ~0.3 s after it), and default thinking was measured
    # at 8-33 s of that on Gemini Flash. Off = each model's own default.
    explain_fast: bool = True

    # --- Accounts and credits (billing phase 2) ------------------------------
    # Off by default: with it off nothing below is used and every request is
    # BYOK exactly as before. On, a request that brings no key of its own runs
    # on Pointr's key, needs a signed-in account and spends its credits.
    accounts_enabled: bool = False
    # Postgres (Neon in production): users, sessions, the usage ledger.
    database_url: str = ""
    # Signs session tokens (HS256). Required, and at least 32 characters,
    # when accounts are enabled.
    session_secret: str = ""
    session_ttl_secs: int = 3600
    refresh_ttl_days: int = 60
    # Where the browser reaches this backend, for OAuth redirect URIs
    # (e.g. https://api.pointr.app). No trailing slash.
    public_base_url: str = "http://localhost:8000"
    google_client_id: str = ""
    google_client_secret: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""
    # The model hosted (non-BYOK) requests run on, and Pointr's key for it.
    hosted_provider: str = "openai"
    hosted_model: str = "gpt-6-luna"
    openai_api_key: str = ""
    # 1 credit = credit_usd of list-price model cost, times credit_markup.
    # Placeholders until a week of usage logs sets them (see the design doc).
    credit_usd: float = 0.0001
    credit_markup: float = 2.0
    free_daily_credits: int = 200
    # A request is admitted only if the account has at least this many
    # credits left: the typical cost of that kind of request.
    typical_credits: dict[str, int] = {"ask": 5, "explain": 10, "agent_step": 5}
    # Abuse limits (accounts/abuse.py).
    user_rate_limit_per_minute: int = 20
    max_free_accounts_per_device: int = 2
    blocked_email_domains: list[str] = []

settings = Settings()
