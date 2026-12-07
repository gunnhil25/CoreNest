from datetime import datetime
from typing import Optional, List, Literal
from pydantic import BaseModel, Field


# Category Schemas
class CategoryBase(BaseModel):
    name: str
    icon: str = "tag"
    color: str = "#75809a"
    sort_order: Optional[int] = 0


class CategoryCreate(CategoryBase):
    pass


class CategoryResponse(CategoryBase):
    id: Optional[int] = None

    class Config:
        from_attributes = True


# Member Schemas
class MemberBase(BaseModel):
    name: str
    sort_order: Optional[int] = 0


class MemberCreate(MemberBase):
    pass


class MemberResponse(MemberBase):
    id: Optional[int] = None

    class Config:
        from_attributes = True


# Reorder Schema
class ReorderPayload(BaseModel):
    names: List[str] = Field(default_factory=list)


# Expense Schemas
class ExpenseBase(BaseModel):
    id: Optional[int] = None
    desc: Optional[str] = ""
    amount: float
    payer: str
    category: str
    date: str
    created_by_user_id: Optional[int] = None
    created_by_name: Optional[str] = None


class ExpenseCreate(ExpenseBase):
    pass


class ExpenseResponse(ExpenseBase):
    class Config:
        from_attributes = True


# Unified Sync Payload (matches frontend /api/data format exactly)
class AppDataSync(BaseModel):
    members: List[str] = Field(default_factory=list)
    categories: List[CategoryBase] = Field(default_factory=list)
    expenses: List[ExpenseBase] = Field(default_factory=list)


# Auth & User Schemas
class UserResponse(BaseModel):
    id: int
    username: str
    display_name: str
    role: str
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class AuthStatusResponse(BaseModel):
    initialized: bool
    authenticated: bool
    user: Optional[UserResponse] = None


class SetupAdminRequest(BaseModel):
    username: str
    display_name: str
    password: str


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class UserCreateRequest(BaseModel):
    username: str
    display_name: str
    password: str
    role: Literal["admin", "user"] = "user"
    add_as_member: bool = True


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    role: Optional[Literal["admin", "user"]] = None
    password: Optional[str] = None


# Health check response
class HealthResponse(BaseModel):
    status: str
    database: str
    timestamp: str


# Offline PWA Sync Schemas
class PwaMutationItem(BaseModel):
    mutation_id: str
    action: Literal["create", "update", "delete"]
    expense_id: Optional[int] = None
    desc: Optional[str] = ""
    amount: Optional[float] = None
    payer: Optional[str] = None
    category: Optional[str] = None
    date: Optional[str] = None


class PwaSyncRequest(BaseModel):
    mutations: List[PwaMutationItem] = Field(default_factory=list)


class PwaSyncResponse(BaseModel):
    status: str
    synced_mutation_ids: List[str] = Field(default_factory=list)
    skipped_reasons: List[str] = Field(default_factory=list)
    synced_at: str
    data: AppDataSync


# Backup & Cloud Connector Schemas
class CloudBackupSettingsPayload(BaseModel):
    dropbox_enabled: bool = False
    dropbox_access_token: Optional[str] = None
    dropbox_folder: str = "/CoreNest"
    gdrive_enabled: bool = False
    gdrive_access_token: Optional[str] = None
    gdrive_folder_id: str = ""
    webdav_enabled: bool = False
    webdav_url: str = ""
    webdav_username: str = ""
    webdav_password: Optional[str] = None


class CloudBackupSettingsResponse(BaseModel):
    dropbox_enabled: bool
    dropbox_has_token: bool
    dropbox_folder: str
    gdrive_enabled: bool
    gdrive_has_token: bool
    gdrive_folder_id: str
    webdav_enabled: bool
    webdav_url: str
    webdav_username: str
    webdav_has_password: bool
    last_cloud_sync_at: Optional[str] = None
    last_cloud_provider: Optional[str] = None


class CloudPushRequest(BaseModel):
    provider: Literal["dropbox", "gdrive", "webdav"]


class BackupJsonPayload(BaseModel):
    schema_version: Optional[str] = None
    exported_at: Optional[str] = None
    members: List[str] = Field(default_factory=list)
    categories: List[CategoryBase] = Field(default_factory=list)
    expenses: List[ExpenseBase] = Field(default_factory=list)


class SnapshotMeta(BaseModel):
    filename: str
    created_at: str
    size_bytes: int
    expense_count: int
