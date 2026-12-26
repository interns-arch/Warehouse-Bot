"""Settings, read from the environment (or .env). Secrets are never printed or logged."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def digits(v: str) -> str:
    return re.sub(r"\D", "", v or "")


def norm_phone(v: str) -> str:
    """A 10-digit Indian number gets 91 in front; anything else keeps its digits."""
    d = digits(v)
    return "91" + d if len(d) == 10 else d


@dataclass(frozen=True)
class Picker:
    user_id: int
    phone: str
    name: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Dealer Portal (warehouse manager login) ---
    dealer_portal_base_url: str = ""
    dealer_portal_login_path: str = "/auth/login"
    dealer_portal_refresh_path: str = "/auth/refresh"
    dealer_portal_timeout_s: float = 30.0
    dealer_portal_cf_client_id: str = ""
    dealer_portal_cf_client_secret: str = ""
    dealer_portal_warehouse_username: str = ""
    dealer_portal_warehouse_password: str = ""
    dealer_portal_warehouse_token: str = ""

    # --- Picking ---
    picking_whatsapp: str = "off"  # on = live
    picking_branch_id: int = 23  # Bijwasan only
    picker_numbers: str = ""  # "portalUserId:919XXXXXXXXX:Name,..."
    picking_report_to: str = ""  # "919XXXXXXXXX:Name,..."
    picker_choice: str = "auto"  # auto = round-robin; manager = PICKING_MANAGER chooses the picker for every order
    picker_choice_ids: str = ""  # portal user ids offered to the manager, in this order; blank = every active picker
    picking_manager: str = ""  # "919XXXXXXXXX:Name,...": who is asked to choose (picker_choice=manager)

    # --- Order alerts: every new order of the branch to WhatsApp (read only; independent of PICKING_WHATSAPP) ---
    order_alerts: str = "off"  # on = live
    order_alerts_to: str = ""  # "919XXXXXXXXX:Name,...": blank = PICKING_MANAGER
    order_alerts_seconds: int = 60
    picking_sweep_minutes: int = 15

    # --- WhatsApp Cloud API ---
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = ""  # the webhook's verify token
    whatsapp_app_secret: str = ""  # checks X-Hub-Signature-256 when set
    whatsapp_graph_version: str = "v21.0"
    hold_outside_window: str = "on"  # off = send even when the 24 hours are shut

    # --- Which WhatsApp to use: "cloud" (Meta's official Cloud API, above) or "openwa" (self-hosted OpenWA gateway) ---
    whatsapp_provider: str = "cloud"

    # --- OpenWA (used when WHATSAPP_PROVIDER=openwa) ---
    openwa_url: str = "http://localhost:2785"
    openwa_api_key: str = ""
    openwa_session_id: str = ""
    openwa_webhook_secret: str = ""  # checks X-OpenWA-Signature when set

    # --- The model that reads a picker's words ---
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"

    # --- This service ---
    portal_status_api_key: str = ""  # x-api-key for POST /api/portal/order-status
    dashboard_api_key: str = ""  # x-api-key for GET /api/picking (blank = open)
    data_dir: str = "data"

    # ---- derived ----
    @property
    def picking_on(self) -> bool:
        return self.picking_whatsapp.strip().lower() in {"on", "true", "yes", "1"}

    @property
    def use_openwa(self) -> bool:
        return self.whatsapp_provider.strip().lower() == "openwa"

    @property
    def pickers(self) -> list[Picker]:
        out: list[Picker] = []
        for item in [x.strip() for x in self.picker_numbers.split(",") if x.strip()]:
            parts = [p.strip() for p in item.split(":")]
            if len(parts) < 2 or not parts[0].isdigit():
                continue
            phone = norm_phone(parts[1])
            if not re.fullmatch(r"\d{10,15}", phone):
                continue
            out.append(Picker(int(parts[0]), phone, ":".join(parts[2:]).strip() or "Picker"))
        return out

    @property
    def report_to(self) -> list[str]:
        return [norm_phone(x.split(":")[0]) for x in self.picking_report_to.split(",") if digits(x.split(":")[0])]

    @property
    def manager_chooses(self) -> bool:
        return self.picker_choice.strip().lower() == "manager"

    @property
    def choice_ids(self) -> list[int]:
        return [int(x) for x in self.picker_choice_ids.replace(" ", "").split(",") if x.isdigit()]

    @property
    def managers(self) -> list[str]:
        return [norm_phone(x.split(":")[0]) for x in self.picking_manager.split(",") if digits(x.split(":")[0])]

    @property
    def order_alerts_on(self) -> bool:
        return self.order_alerts.strip().lower() in {"on", "true", "yes", "1"}

    @property
    def alert_numbers(self) -> list[str]:
        own = [norm_phone(x.split(":")[0]) for x in self.order_alerts_to.split(",") if digits(x.split(":")[0])]
        return own or self.managers

    @property
    def has_warehouse_login(self) -> bool:
        return bool(self.dealer_portal_warehouse_username or self.dealer_portal_warehouse_token)

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p


@lru_cache
def get_settings() -> Settings:
    return Settings()
