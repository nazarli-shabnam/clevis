from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class SyncInstallationsInput(BaseModel):
    # Closed sets: with no installation_id nothing verifies these against GitHub, so a free string would be
    # stored and echoed back to the UI as-is.
    auth_mode: Literal["app", "pat"] = "app"
    account_login: str
    account_type: Literal["Organization", "User"] = "Organization"
    installation_id: int | None = None


class SyncInstallationsResponse(BaseModel):
    synced: bool
    token_ref: str


class InstallationLookupOut(BaseModel):
    account_login: str
    account_type: str


class BlockedFeatureOut(BaseModel):
    feature: str
    label: str
    missing: dict[str, str]


class AutomationPermissionOut(BaseModel):
    """One optional automation, the permissions it needs, and which of those the install lacks."""

    feature: str
    label: str
    required: dict[str, str]
    description: str = ""
    # Empty both when everything is granted and when permissions were never synced
    # (`permissions_synced_at` is None) -- the UI tells those apart off the timestamp.
    missing: dict[str, str] = {}


class PendingInstallationOut(BaseModel):
    """An organization installation GitHub announced that nobody has connected to Clevis yet, as it concerns the
    signed-in user: ``approver`` completed it on GitHub (and can connect it), ``requester`` asked for it."""

    installation_id: int
    account_login: str
    created_at: datetime
    role: Literal["approver", "requester"]


class InstallationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    account_login: str
    account_type: str
    installation_id: int | None
    created_at: datetime
    # `permissions_synced_at` is None for installs that predate permission tracking --
    # `blocked_features` is empty too, so the UI shows "not yet checked" not a false "all good".
    permissions_synced_at: datetime | None = None
    suspended_at: datetime | None = None
    # GitHub's repository_selection ("all"/"selected"), read live only when the caller asks (?selection=true);
    # None when unreadable, so an unknown never renders as "all".
    repository_selection: Literal["all", "selected"] | None = None
    blocked_features: list[BlockedFeatureOut] = []
    # Every optional automation (blocked or not), for the Permissions doctor view.
    automations: list[AutomationPermissionOut] = []
