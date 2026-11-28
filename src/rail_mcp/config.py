"""Settings, all from the environment (README, "Configuration")."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass

from . import PROJECT_URL


class ConfigError(Exception):
    """A setting that can't work, said in plain words."""


@dataclass(frozen=True)
class Config:
    listen: str = "127.0.0.1"
    port: int = 8080
    # The public host name the connector answers on. Set, only requests for it reach /mcp.
    host: str = ""
    # Cloudflare Access: all three, or none (and then only on loopback)
    access_team_domain: str = ""
    access_aud: str = ""
    access_email: str = ""
    transitous_url: str = "https://api.transitous.org"
    # Transitous asks every client to say who it is and how to reach its maker
    contact: str = PROJECT_URL
    # Transitous asks to hear from clients that send more than 720 /plan requests a day
    plans_per_day: int = 300
    language: str = "en"
    # NS's own API (fares, disruptions): a key from https://apiportal.ns.nl, Ns-App product
    ns_api_key: str = ""
    # DB's OpenBoards (German boards' details, disruptions): an application at the DB API Marketplace
    db_client_id: str = ""
    db_api_key: str = ""
    # Swiss fares: opentransportdata.swiss tokens for OJP 2.0 (stations, trips) and OJP Fare (prices)
    otd_ojp_token: str = ""
    otd_ojpfare_token: str = ""
    # Italy's live data from ViaggiaTreno (Trenitalia's site): its terms allow personal, informational use only
    viaggiatreno: bool = False
    # French fares from SNCF Voyageurs' open data (ODbL, no key): on unless switched off
    sncf_fares: bool = True

    @property
    def access_on(self) -> bool:
        return bool(self.access_team_domain and self.access_aud and self.access_email)


def _int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, not {raw!r}") from None
    if not lo <= v <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return v


def is_loopback(addr: str) -> bool:
    if addr == "localhost":
        return True
    try:
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def load() -> Config:
    env = os.environ.get
    cfg = Config(
        listen=env("RAIL_MCP_LISTEN", "127.0.0.1").strip(),
        port=_int("RAIL_MCP_PORT", 8080, 1, 65535),
        host=env("RAIL_MCP_HOST", "").strip().lower(),
        access_team_domain=env("ACCESS_TEAM_DOMAIN", "").strip(),
        access_aud=env("ACCESS_AUD", "").strip(),
        access_email=env("ACCESS_EMAIL", "").strip(),
        transitous_url=env("TRANSITOUS_URL", "https://api.transitous.org").strip().rstrip("/"),
        contact=env("RAIL_MCP_CONTACT", "").strip() or PROJECT_URL,
        # 700 at most: past 720 a day Transitous wants to be asked first
        plans_per_day=_int("RAIL_MCP_PLANS_PER_DAY", 300, 1, 700),
        language=env("RAIL_MCP_LANGUAGE", "en").strip() or "en",
        ns_api_key=env("NS_API_KEY", "").strip(),
        db_client_id=env("DB_CLIENT_ID", "").strip(),
        db_api_key=env("DB_API_KEY", "").strip(),
        otd_ojp_token=env("OTD_OJP_TOKEN", "").strip(),
        otd_ojpfare_token=env("OTD_OJPFARE_TOKEN", "").strip(),
        viaggiatreno=env("RAIL_MCP_VIAGGIATRENO", "").strip().lower() in ("1", "true", "yes", "on"),
        sncf_fares=env("RAIL_MCP_SNCF_FARES", "on").strip().lower() not in ("0", "false", "no", "off"),
    )
    if bool(cfg.otd_ojp_token) != bool(cfg.otd_ojpfare_token):
        raise ConfigError("Set both OTD_OJP_TOKEN and OTD_OJPFARE_TOKEN, or neither")
    if bool(cfg.db_client_id) != bool(cfg.db_api_key):
        raise ConfigError("Set both DB_CLIENT_ID and DB_API_KEY, or neither")
    if cfg.ns_api_key and not cfg.ns_api_key.isalnum():
        raise ConfigError("NS_API_KEY should be the portal's key: letters and digits only")
    access = (cfg.access_team_domain, cfg.access_aud, cfg.access_email)
    if any(access) and not all(access):
        raise ConfigError("Set all of ACCESS_TEAM_DOMAIN, ACCESS_AUD and ACCESS_EMAIL, or none of them")
    if not cfg.transitous_url.startswith("https://"):
        raise ConfigError("TRANSITOUS_URL must be an https:// address")
    if any(c.isspace() or c in "()" for c in cfg.contact):
        raise ConfigError("RAIL_MCP_CONTACT must be one URL or e-mail address, with no spaces or brackets")
    return cfg
