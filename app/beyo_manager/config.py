from typing import Annotated
import os

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _resolve_env_file() -> str:
    app_env = (os.getenv("APP_ENV") or "development").strip().lower()
    if app_env == "testing":
        return ".env.testing"
    if app_env == "validation":
        return ".env.validation"
    if app_env == "production":
        return ".env.production"
    return ".env"


class Settings(BaseSettings):
    # Core
    secret_key: str | None = Field(default=None, alias="SECRET_KEY")
    jwt_secret_key: str | None = Field(default=None, alias="JWT_SECRET_KEY")

    # Database - must use asyncpg driver: postgresql+asyncpg://...
    database_url: str | None = Field(default=None, alias="DATABASE_URL")
    test_slot: str | None = Field(default=None, alias="BEYO_TEST_SLOT")

    # Redis
    redis_url: str | None = Field(default=None, alias="REDIS_URL")
    redis_key_prefix: str = Field(default="beyo_manager", alias="REDIS_KEY_PREFIX")

    # Database pool
    db_pool_size: int = Field(default=10, alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=20, alias="DB_MAX_OVERFLOW")
    db_pool_recycle: int = Field(default=1800, alias="DB_POOL_RECYCLE")

    # Request / Performance
    request_timeout_seconds: int = Field(default=30, alias="REQUEST_TIMEOUT_SECONDS")
    slow_query_threshold_ms: int = Field(default=500, alias="SLOW_QUERY_THRESHOLD_MS")
    presence_debounce_seconds: int = Field(default=30, alias="PRESENCE_DEBOUNCE_SECONDS")

    # CORS
    frontend_origins: Annotated[list[str], NoDecode] = Field(
        default=["http://localhost:5173"],
        alias="FRONTEND_ORIGINS",
    )

    # JWT
    jwt_access_token_expire_minutes: int = Field(default=30, alias="JWT_ACCESS_TOKEN_EXPIRE_MINUTES")
    jwt_refresh_token_expire_days: int = Field(default=30, alias="JWT_REFRESH_TOKEN_EXPIRE_DAYS")
    auth_refresh_cookie_secure: bool | None = Field(default=None, alias="AUTH_REFRESH_COOKIE_SECURE")
    auth_refresh_cookie_samesite: str = Field(default="lax", alias="AUTH_REFRESH_COOKIE_SAMESITE")
    auth_refresh_cookie_path: str = Field(default="/", alias="AUTH_REFRESH_COOKIE_PATH")
    auth_refresh_cookie_domain: str | None = Field(default=None, alias="AUTH_REFRESH_COOKIE_DOMAIN")
    auth_refresh_cookie_max_age_seconds: int | None = Field(default=None, alias="AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS")

    # VAPID (Web Push)
    vapid_private_key:   str | None = Field(default=None, alias="VAPID_PRIVATE_KEY")
    vapid_public_key:    str | None = Field(default=None, alias="VAPID_PUBLIC_KEY")
    vapid_contact_email: str        = Field(default="admin@example.com", alias="VAPID_CONTACT_EMAIL")

    # External partner APIs
    beyo_vintage_api_key: str | None = Field(default=None, alias="BEYO_VINTAGE_API_KEY")
    location_tracker_api_key: str | None = Field(default=None, alias="LOCATION_TRACKER_API_KEY")
    location_tracker_base_url: str | None = Field(default=None, alias="LOCATION_TRACKER_BASE_URL")
    location_tracker_timeout_seconds: float = Field(default=10.0, alias="LOCATION_TRACKER_TIMEOUT_SECONDS")
    manager_api_key_to_location_tracker_app: str | None = Field(default=None, alias="MANAGER_API_KEY_TO_LOCATION_TRACKER_APP")
    location_tracker_webhook_workspace_id: str | None = Field(default=None, alias="LOCATION_TRACKER_WEBHOOK_WORKSPACE_ID")
    # Session Manager (the photography app): its own inbound key, same X-API-KEY header, and
    # its own workspace setting (owner decisions D4, D13). Unset key = every call is a 401.
    manager_api_key_to_session_manager_app: str | None = Field(default=None, alias="MANAGER_API_KEY_TO_SESSION_MANAGER_APP")
    session_manager_workspace_id: str | None = Field(default=None, alias="SESSION_MANAGER_WORKSPACE_ID")
    stock_demand_webhook_timeout_ms: int = Field(default=5000, alias="STOCK_DEMAND_WEBHOOK_TIMEOUT_MS")
    # Log the inbound body of the Scanner stock webhooks. On by default: these
    # bodies are item categories and properties, never credentials, and they are
    # the only record of what Scanner actually sent. Turn it off to keep bodies
    # out of the log stream.
    stock_webhook_log_payloads: bool = Field(default=True, alias="STOCK_WEBHOOK_LOG_PAYLOADS")

    # Environment
    environment: str = Field(default="development", alias="ENVIRONMENT")

    # File storage
    storage_provider: str = Field(default="local", alias="STORAGE_PROVIDER")
    storage_bucket: str | None = Field(default=None, alias="STORAGE_BUCKET")
    storage_region: str | None = Field(default=None, alias="STORAGE_REGION")
    storage_endpoint_url: str | None = Field(default=None, alias="STORAGE_ENDPOINT_URL")
    storage_public_base_url: str | None = Field(default=None, alias="STORAGE_PUBLIC_BASE_URL")
    aws_access_key_id: str | None = Field(default=None, alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str | None = Field(default=None, alias="AWS_SECRET_ACCESS_KEY")
    local_storage_path: str = Field(default="/tmp/beyo_manager-uploads", alias="LOCAL_STORAGE_PATH")
    local_storage_host: str = Field(default="http://localhost:8000", alias="LOCAL_STORAGE_HOST")

    # Idle sleep mode — see 22_performance.md
    sleep_mode_enabled: bool = Field(default=True, alias="SLEEP_MODE_ENABLED")
    idle_sleep_threshold_seconds: int = Field(default=600, alias="IDLE_SLEEP_THRESHOLD_SECONDS")

    # Background tasks that reach third parties (email, Web Push, Shopify, Scanner,
    # outbound webhooks) — see services/infra/execution/outbound.py. When false the
    # router cancels them instead of queueing them. Defaults to true so a host whose
    # env predates the setting keeps today's behaviour; deployments set it explicitly.
    outbound_integrations_enabled: bool = Field(default=True, alias="OUTBOUND_INTEGRATIONS_ENABLED")

    # Background processes touch this file every few seconds when set; the container
    # health check reads its age (beyo_manager/workers/heartbeat.py).
    worker_heartbeat_file: str | None = Field(default=None, alias="WORKER_HEARTBEAT_FILE")
    # The task router and both schedulers touch this file after each loop iteration
    # whose database work succeeded; a readiness check reads its age. Unset: off.
    worker_progress_file: str | None = Field(default=None, alias="WORKER_PROGRESS_FILE")

    # Email IDLE watcher
    email_idle_enabled: bool = Field(default=False, alias="EMAIL_IDLE_ENABLED")
    email_idle_shard_count: int = Field(default=1, alias="EMAIL_IDLE_SHARD_COUNT")
    email_idle_shard_index: int = Field(default=0, alias="EMAIL_IDLE_SHARD_INDEX")
    email_idle_reconcile_seconds: int = Field(default=30, alias="EMAIL_IDLE_RECONCILE_SECONDS")
    email_idle_renew_seconds: int = Field(default=1500, alias="EMAIL_IDLE_RENEW_SECONDS")
    email_idle_debounce_seconds: int = Field(default=5, alias="EMAIL_IDLE_DEBOUNCE_SECONDS")
    email_idle_backoff_max_seconds: int = Field(default=300, alias="EMAIL_IDLE_BACKOFF_MAX_SECONDS")

    # Bootstrap
    bootstrap_secret: str | None = Field(default=None, alias="BOOTSTRAP_SECRET")
    bootstrap_admin_email: str | None = Field(default=None, alias="BOOTSTRAP_ADMIN_EMAIL")
    bootstrap_admin_username: str | None = Field(default=None, alias="BOOTSTRAP_ADMIN_USERNAME")
    bootstrap_admin_password: str | None = Field(default=None, alias="BOOTSTRAP_ADMIN_PASSWORD")
    bootstrap_workspace_name: str = Field(default="My Workspace", alias="BOOTSTRAP_WORKSPACE_NAME")
    bootstrap_workspace_timezone: str = Field(default="UTC", alias="BOOTSTRAP_WORKSPACE_TIMEZONE")
    # Initial password for the seeded worker accounts, applied only when an account is created.
    bootstrap_worker_password: str | None = Field(default=None, alias="BOOTSTRAP_WORKER_PASSWORD")
    # Seeded SMTP/IMAP mailbox. Both unset (the default) skips the email seed.
    bootstrap_email_address: str | None = Field(default=None, alias="BOOTSTRAP_EMAIL_ADDRESS")
    bootstrap_email_app_password: str | None = Field(default=None, alias="BOOTSTRAP_EMAIL_APP_PASSWORD")

    # Reset (development only)
    reset_secret: str = Field(default="", alias="RESET_SECRET")

    # Bootstrap, wipe-db and reset are refused unless this is true AND ENVIRONMENT is
    # explicitly a non-production value. Production refuses them regardless.
    destructive_endpoints_enabled: bool = Field(default=False, alias="DESTRUCTIVE_ENDPOINTS_ENABLED")
    field_encryption_key: str | None = Field(default=None, alias="FIELD_ENCRYPTION_KEY")

    # Shopify
    shopify_client_id: str | None = Field(default=None, alias="SHOPIFY_CLIENT_ID")
    shopify_client_secret: str | None = Field(default=None, alias="SHOPIFY_CLIENT_SECRET")
    shopify_app_scopes: str = Field(
        default=(
            "read_products,write_products,read_orders,write_orders,read_customers,write_customers,"
            "read_all_orders,read_metaobject_definitions,read_metaobjects,read_locations,write_inventory"
        ),
        alias="SHOPIFY_APP_SCOPES",
    )
    shopify_redirect_uri: str | None = Field(default=None, alias="SHOPIFY_REDIRECT_URI")
    shopify_oauth_redirect_url: str | None = Field(default=None, alias="SHOPIFY_OAUTH_REDIRECT_URL")
    shopify_api_version: str = Field(default="2026-01", alias="SHOPIFY_API_VERSION")
    shopify_webhook_base_url: str | None = Field(default=None, alias="SHOPIFY_WEBHOOK_BASE_URL")
    shopify_integration_debug_logs: bool = Field(default=False, alias="SHOPIFY_INTEGRATION_DEBUG_LOGS")
    shopify_webhook_secret: str | None = Field(default=None, alias="SHOPIFY_WEBHOOK_SECRET")
    # False: no Shopify webhook topic is subscribed. The next webhook sync for a shop
    # deletes the subscriptions this backend owns and marks them REMOVED; the
    # integration and its token stay (outbound pushes continue). True (the default,
    # the legacy server) keeps today's registry. See domain/shopify/webhook_registry.py.
    shopify_webhooks_enabled: bool = Field(default=True, alias="SHOPIFY_WEBHOOKS_ENABLED")

    # Connecteam time-activity webhook
    connecteam_webhook_secret: str | None = Field(default=None, alias="CONNECTEAM_WEBHOOK_SECRET")
    connecteam_webhook_enabled: bool = Field(default=True, alias="CONNECTEAM_WEBHOOK_ENABLED")
    connecteam_webhook_dedup_ttl_seconds: int = Field(default=604800, alias="CONNECTEAM_WEBHOOK_DEDUP_TTL_SECONDS")

    # Connecteam Time Clock REST API (used by the historical shift-curation script).
    connecteam_api_key: str | None = Field(default=None, alias="CONNECTEAM_API_KEY")
    connecteam_api_base_url: str = Field(
        default="https://api.connecteam.com", alias="CONNECTEAM_API_BASE_URL"
    )
    connecteam_time_clock_id: str | None = Field(default=None, alias="CONNECTEAM_TIME_CLOCK_ID")

    model_config = SettingsConfigDict(
        # Load deterministic env profile selected by APP_ENV.
        # APP_ENV can be: development | testing | validation | production.
        env_file=_resolve_env_file(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        env_ignore_empty=True,
        extra="ignore",
    )

    @field_validator("frontend_origins", mode="before")
    @classmethod
    def _parse_origins(cls, v: object) -> list[str]:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v  # type: ignore[return-value]

    @model_validator(mode="after")
    def _require_critical_settings(self):
        self.auth_refresh_cookie_samesite = self.auth_refresh_cookie_samesite.lower().strip()
        if self.auth_refresh_cookie_samesite not in {"lax", "strict", "none"}:
            raise ValueError("AUTH_REFRESH_COOKIE_SAMESITE must be one of: lax, strict, none")

        # Default to secure cookies outside local/test profiles.
        if self.auth_refresh_cookie_secure is None:
            self.auth_refresh_cookie_secure = self.environment not in {"development", "testing", "validation"}

        # Browser policy: SameSite=None requires Secure.
        if self.auth_refresh_cookie_samesite == "none" and not self.auth_refresh_cookie_secure:
            raise ValueError("AUTH_REFRESH_COOKIE_SAMESITE=none requires AUTH_REFRESH_COOKIE_SECURE=true")

        required = ["secret_key", "jwt_secret_key", "database_url", "redis_url"]
        missing = [name for name in required if not getattr(self, name)]
        if missing:
            raise ValueError(f"Missing required settings: {', '.join(missing)}")
        if self.connecteam_webhook_enabled and not self.connecteam_webhook_secret:
            raise ValueError("CONNECTEAM_WEBHOOK_SECRET is required when CONNECTEAM_WEBHOOK_ENABLED=true")
        if self.connecteam_webhook_dedup_ttl_seconds < 900:
            raise ValueError("CONNECTEAM_WEBHOOK_DEDUP_TTL_SECONDS must be at least 900")
        return self

    def validate_email_idle_settings(self) -> None:
        if self.email_idle_shard_count < 1:
            raise ValueError("EMAIL_IDLE_SHARD_COUNT must be >= 1.")
        if not 0 <= self.email_idle_shard_index < self.email_idle_shard_count:
            raise ValueError("EMAIL_IDLE_SHARD_INDEX must be within [0, EMAIL_IDLE_SHARD_COUNT).")
        if self.email_idle_renew_seconds <= 0 or self.email_idle_renew_seconds > 1680:
            raise ValueError("EMAIL_IDLE_RENEW_SECONDS must be within 1..1680.")
        if self.email_idle_reconcile_seconds <= 0:
            raise ValueError("EMAIL_IDLE_RECONCILE_SECONDS must be > 0.")
        if self.email_idle_debounce_seconds <= 0:
            raise ValueError("EMAIL_IDLE_DEBOUNCE_SECONDS must be > 0.")
        if self.email_idle_backoff_max_seconds <= 0 or self.email_idle_backoff_max_seconds > 3600:
            raise ValueError("EMAIL_IDLE_BACKOFF_MAX_SECONDS must be within 1..3600.")


settings = Settings()
