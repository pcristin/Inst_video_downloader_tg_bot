# src/instagram_video_bot/config/settings.py
"""Application settings and configuration management."""

import logging
import os
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings."""

    # Development mode
    DEV_MODE: bool = False

    # Bot settings
    BOT_TOKEN: str = ""
    BOT_TOKEN_FILE: Optional[Path] = None
    BOT_OWNER_USER_ID: Optional[int] = None
    BOT_MIGRATION_TARGET_USERNAME: Optional[str] = None
    BOT_LEGACY_REDIRECT_MODE: bool = False
    TELEGRAM_API_ID: Optional[int] = None
    TELEGRAM_API_HASH: Optional[SecretStr] = None
    TELEGRAM_LOCAL_MODE: bool = False
    TELEGRAM_BOT_API_BASE_URL: str = "http://telegram-bot-api:8081/bot"
    TELEGRAM_BOT_API_BASE_FILE_URL: str = "http://telegram-bot-api:8081/file/bot"
    TELEGRAM_MAX_UPLOAD_BYTES: int = 500 * 1024 * 1024
    TELEGRAM_LARGE_FILE_CACHE_THRESHOLD_BYTES: int = 50 * 1024 * 1024
    ACCOUNT_FAILURE_THRESHOLD: int = 2
    ACCOUNT_LOW_WATERMARK: int = 3
    ACCOUNT_ALERT_COOLDOWN_SECONDS: int = 60 * 60
    INSTAGRAM_FAILURE_ALERT_WINDOW_HOURS: int = Field(default=24, ge=1)
    INSTAGRAM_FAILURE_ALERT_MIN_REQUESTS: int = Field(default=5, ge=1)
    INSTAGRAM_FAILURE_ALERT_RATE: float = Field(default=0.30, ge=0, le=1)

    # Instagram credentials
    IG_USERNAME: str = ""
    IG_PASSWORD: str = ""

    # Two-factor authentication
    TOTP_SECRET: Optional[str] = None

    # Fast Instagram extraction (primary path before authenticated fallback)
    SQLITE_BUSY_TIMEOUT_SECONDS: float = 0.1
    TELEGRAM_STATUS_TIMEOUT_SECONDS: float = 0.5
    TELEGRAM_MEDIA_STAGE_CONCURRENCY: int = Field(default=2, ge=1)
    IG_PUBLIC_METADATA_TIMEOUT_SECONDS: float = 15.0
    IG_PUBLIC_PAGE_FIRST: bool = False
    IG_PUBLIC_RATE_LIMIT_COOLDOWN_SECONDS: int = Field(default=300, ge=1)
    # Explicit opt-in for account-free public posts. A key alone never enables billing.
    INSTAGRAM_PUBLIC_PROVIDER: Literal[
        "legacy", "cobalt", "cobalt_brightdata", "brightdata"
    ] = "legacy"
    BRIGHTDATA_API_KEY: Optional[SecretStr] = None
    BRIGHTDATA_API_KEY_FILE: Optional[Path] = None
    BRIGHTDATA_TIMEOUT_SECONDS: float = Field(default=90.0, gt=0)
    INSTAGRAM_ACQUISITION_TIMEOUT_SECONDS: float = 300.0
    INSTAGRAM_AUTH_FIRST_ENABLED: bool = True
    INSTAGRAM_AUTH_FIRST_TIMEOUT_SECONDS: float = 20.0
    INSTAGRAM_DELIVERY_RACE_ENABLED: bool = True
    INSTAGRAM_DELIVERY_RACE_MAX_ACTIVE: int = 2
    INSTAGRAM_NORMALIZATION_CONCURRENCY: int = 1
    INSTAGRAM_NORMALIZATION_PRESET: Literal[
        "ultrafast",
        "superfast",
        "veryfast",
        "faster",
        "fast",
        "medium",
        "slow",
        "slower",
        "veryslow",
        "placebo",
    ] = "veryfast"
    IG_FAST_FAILURE_THRESHOLD: int = 3
    IG_FAST_CIRCUIT_COOLDOWN_SECONDS: float = 300.0
    IG_PUBLIC_PREFER_COMPATIBLE_FORMATS: bool = True
    IG_PUBLIC_PREFER_SMALLER_FORMATS: bool = True
    IG_PUBLIC_MAX_HEIGHT: int = 0  # Zero preserves source resolution.
    IG_PUBLIC_MAX_SOURCE_BYTES: int = (
        0  # Zero avoids selecting a lower-quality source by size.
    )
    IG_FAST_METHOD_ENABLED: bool = True
    IG_FAST_TIMEOUT_CONNECT: int = 10
    IG_FAST_TIMEOUT_READ: int = 45
    IG_FAST_TOTAL_BUDGET_SECONDS: float = 10.0
    IG_FAST_METADATA_TIMEOUT_CONNECT_SECONDS: float = 5.0
    IG_FAST_METADATA_TIMEOUT_READ_SECONDS: float = 8.0
    IG_FALLBACK_YTDLP_TIMEOUT_SECONDS: float = 15.0
    IG_FAST_MIN_DELAY_BETWEEN_DOWNLOADS: float = 0.5
    IG_FAST_RANDOM_DELAY_MIN_SECONDS: float = 0.0
    IG_FAST_RANDOM_DELAY_MAX_SECONDS: float = 0.0
    IG_FAST_MAX_MEDIA_DOWNLOAD_WORKERS: int = 4
    IG_AUTH_COOKIES_FILE: Optional[Path] = None
    IG_AUTH_MAX_CONTEXTS_PER_ATTEMPT: int = 2
    IG_AUTH_CONTEXT_COOLDOWN_SECONDS: float = 900.0

    # Proxy settings (single proxy for backward compatibility)
    PROXY_HOST: Optional[str] = None
    PROXY_PORT: Optional[int] = None
    PROXY_USERNAME: Optional[str] = None
    PROXY_PASSWORD: Optional[str] = None

    # Multiple proxy support (format: proxy1,proxy2,proxy3...)
    # Each proxy format: user:pass@host:port or host:port
    PROXIES: Optional[str] = None

    # Paths - simplified
    BASE_DIR: Path = Path(__file__).parent.parent.parent.parent
    TEMP_DIR: Path = Path(os.getenv("TEMP_DIR", BASE_DIR / "temp"))
    CACHE_DIR: Path = Path(os.getenv("CACHE_DIR", TEMP_DIR / "result_cache"))
    STATE_DB_PATH: Path = Path(
        os.getenv("STATE_DB_PATH", TEMP_DIR / "bot_state.sqlite3")
    )
    # BaseSettings resolves environment overrides at construction time.
    ACCOUNT_STATE_FILE: Path = BASE_DIR / "accounts_state.json"

    # Note: No longer need COOKIES_FILE - instagrapi uses session files

    # Logging
    LOG_LEVEL: str = "INFO"

    # Feature flags
    QUEUE_MANAGER_ENABLED: bool = True
    RESULT_CACHE_ENABLED: bool = True
    GROUP_STATS_ENABLED: bool = True
    YOUTUBE_SHORTS_ENABLED: bool = True
    DUPLICATE_SUPPRESSION_ENABLED: bool = True
    INLINE_MODE_ENABLED: bool = True
    INLINE_SUBSCRIPTION_REQUIRED: bool = True
    INLINE_SUBSCRIPTION_STARS: int = 1
    INLINE_SUBSCRIPTION_PERIOD_SECONDS: int = 30 * 24 * 60 * 60
    INLINE_ONE_TIME_ENABLED: bool = False
    INLINE_ONE_TIME_STARS: int = 1
    INLINE_SESSION_TTL_SECONDS: int = 15 * 60
    INLINE_ONE_TIME_CLAIM_RECOVERY_SECONDS: int = 6 * 60 * 60
    INLINE_STORAGE_CHAT_ID: Optional[int] = None
    INLINE_FREE_SUCCESSFUL_DELIVERIES: int = 3
    INLINE_SUBSCRIPTION_AUTO_REFUND_FAILURE_THRESHOLD: float = 0.30

    # Concurrency and caching
    GLOBAL_MAX_CONCURRENT_JOBS: int = 3
    CHAT_MAX_CONCURRENT_JOBS: int = 2
    USER_MAX_ACTIVE_JOBS: int = 1
    INSTAGRAM_MAX_CONCURRENT_JOBS: int = 2
    TWITTER_MAX_CONCURRENT_JOBS: int = 3
    YOUTUBE_SHORTS_MAX_CONCURRENT_JOBS: int = 3
    INSTAGRAM_PROVIDER_TIMEOUT_SECONDS: float = 180.0
    INSTAGRAM_ISOLATED_WORKERS_ENABLED: bool = True
    INSTAGRAM_DETACHED_WORKER_LEASE_SECONDS: float = 300.0
    PROVIDER_TRANSIENT_RETRY_ATTEMPTS: int = 2
    PROVIDER_RETRY_BACKOFF_SECONDS: float = 0.8
    INSTAGRAM_ACCOUNT_LEASE_WAIT_SECONDS: float = 20.0
    RECENT_RESULT_TTL_SECONDS: int = 60 * 60 * 4
    MAX_LINKS_PER_MESSAGE: int = 5
    USER_RATE_LIMIT_REQUESTS: int = 10
    USER_RATE_LIMIT_WINDOW_SECONDS: int = 10 * 60
    TELEGRAM_CONCURRENT_UPDATES: int = 4
    TELEGRAM_CONNECTION_POOL_SIZE: int = 16
    TELEGRAM_MEDIA_WRITE_TIMEOUT_SECONDS: float = 60.0
    TELEGRAM_MEDIA_READ_TIMEOUT_SECONDS: float = 120.0
    TELEGRAM_MEDIA_CONNECT_TIMEOUT_SECONDS: float = 20.0
    TELEGRAM_MEDIA_POOL_TIMEOUT_SECONDS: float = 30.0
    TELEGRAM_MEDIA_UPLOAD_RETRY_ATTEMPTS: int = 2
    TELEGRAM_MEDIA_UPLOAD_RETRY_BACKOFF_SECONDS: float = 1.0
    TELEGRAM_MEDIA_STORAGE_CHAT_ID: Optional[int] = None

    # Docker-specific settings
    RUNNING_IN_DOCKER: bool = os.path.exists("/.dockerenv")

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        env_ignore_empty=True,
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if self.BOT_TOKEN_FILE is not None:
            if self.BOT_TOKEN:
                raise ValueError("Configure only one of BOT_TOKEN and BOT_TOKEN_FILE")
            try:
                token = self.BOT_TOKEN_FILE.read_text(encoding="utf-8").strip()
            except OSError as error:
                raise ValueError("BOT_TOKEN_FILE is not readable") from error
            if not token or any(character.isspace() for character in token):
                raise ValueError("BOT_TOKEN_FILE must contain one non-empty token")
            self.BOT_TOKEN = token
        if self.BRIGHTDATA_API_KEY_FILE is not None:
            if self.BRIGHTDATA_API_KEY:
                raise ValueError("Use only one Bright Data key source")
            try:
                key = self.BRIGHTDATA_API_KEY_FILE.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                raise ValueError("BRIGHTDATA_API_KEY_FILE is not readable") from None
            self.BRIGHTDATA_API_KEY = SecretStr(key)
        if self.INSTAGRAM_PUBLIC_PROVIDER in ("brightdata", "cobalt_brightdata"):
            key = (
                self.BRIGHTDATA_API_KEY.get_secret_value()
                if self.BRIGHTDATA_API_KEY
                else ""
            )
            if not key or not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError(
                    "Bright Data requires one non-empty BRIGHTDATA_API_KEY or key file"
                )
        # Ensure directories exist
        self.TEMP_DIR.mkdir(parents=True, exist_ok=True)
        self.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # Create sessions directory
        (self.BASE_DIR / "sessions").mkdir(parents=True, exist_ok=True)
        self.STATE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.ACCOUNT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)

    def get_proxy_list(self) -> List[str]:
        """Get list of proxies from PROXIES setting."""
        if not self.PROXIES:
            return []

        proxies: List[str] = []
        for raw_proxy in self.PROXIES.split(","):
            raw_proxy = raw_proxy.strip()
            if not raw_proxy:
                continue

            normalized = self._normalize_proxy(raw_proxy)
            if normalized:
                proxies.append(normalized)
            else:
                logging.getLogger(__name__).warning("Skipping invalid proxy definition")
        return proxies

    def get_single_proxy(self) -> Optional[str]:
        """Get single proxy from old-style settings (backward compatibility)."""
        if self.PROXY_HOST and self.PROXY_PORT:
            if self.PROXY_USERNAME and self.PROXY_PASSWORD:
                return f"http://{self.PROXY_USERNAME}:{self.PROXY_PASSWORD}@{self.PROXY_HOST}:{self.PROXY_PORT}"
            else:
                return f"http://{self.PROXY_HOST}:{self.PROXY_PORT}"
        return None

    @staticmethod
    def _normalize_proxy(proxy: str) -> Optional[str]:
        """Normalize various proxy formats into a URL with credentials."""
        proxy = proxy.strip()
        if not proxy:
            return None

        scheme = "http"
        remainder = proxy

        if "://" in proxy:
            scheme, remainder = proxy.split("://", 1)
            scheme = scheme or "http"

        if "@" in remainder:
            # Already contains credentials separator
            return f"{scheme}://{remainder}"

        parts = remainder.split(":")
        if len(parts) == 2:
            host, port = parts
            return f"{scheme}://{host}:{port}"

        if len(parts) == 4:
            host, port, username, password = parts
            return f"{scheme}://{username}:{password}@{host}:{port}"

        return None


settings = Settings()
