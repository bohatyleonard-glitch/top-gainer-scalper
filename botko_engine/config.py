"""Validated configuration. This development build is deliberately DEMO-only."""
from dataclasses import dataclass
import os
from urllib.parse import urlparse


class ConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    mode: str
    okx_base_url: str
    api_key: str
    secret: str
    passphrase: str
    database_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        mode = os.getenv("BOTKO_MODE", "DEMO").strip().upper()
        if mode != "DEMO":
            raise ConfigurationError(
                "Botko Engine v1.0 povoľuje iba DEMO režim. LIVE je zablokovaný."
            )
        base_url = os.getenv("OKX_DEMO_BASE_URL", "https://eea.okx.com").strip().rstrip("/")
        if not base_url.startswith("https://"):
            raise ConfigurationError("OKX DEMO URL musí používať HTTPS.")
        hostname = (urlparse(base_url).hostname or "").lower()
        if hostname != "eea.okx.com":
            raise ConfigurationError("Botko povoľuje iba oficiálny OKX EEA host https://eea.okx.com.")
        return cls(
            mode="DEMO",
            okx_base_url=base_url,
            api_key=os.getenv("OKX_API_KEY", "").strip(),
            secret=os.getenv("OKX_SECRET", "").strip(),
            passphrase=os.getenv("OKX_PASSPHRASE", "").strip(),
            database_path=os.getenv("BOTKO_DB_PATH", "./data/botko_engine.sqlite3").strip(),
        )

    def require_credentials(self) -> None:
        if not all((self.api_key, self.secret, self.passphrase)):
            raise ConfigurationError("Na súkromné OKX DEMO endpointy sú potrebné všetky tri API údaje.")
