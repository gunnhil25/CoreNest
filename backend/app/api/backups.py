import asyncio
import base64
import csv
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.pwa_sync import fetch_app_data_snapshot
from backend.app.api.sync import sync_all_data
from backend.app.auth_deps import get_current_user, require_admin
from backend.app.config import settings
from backend.app.database import get_db
from backend.app.models import BackupSettingsModel, ExpenseModel, UserModel
from backend.app.schemas import (
    AppDataSync,
    BackupJsonPayload,
    CloudBackupSettingsPayload,
    CloudBackupSettingsResponse,
    CloudPushRequest,
    SnapshotMeta,
)

router = APIRouter(prefix="/api/backups", tags=["Backups"])

SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9._-]+\.json$")


def _backup_dir() -> Path:
    d = Path(settings.BACKUP_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_snapshot_path(filename: str) -> Path:
    if not SAFE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid snapshot filename")
    root = _backup_dir().resolve()
    target = (root / filename).resolve()
    if root not in target.parents:
        raise HTTPException(status_code=400, detail="Invalid snapshot path")
    return target


async def _get_or_create_backup_settings(db: AsyncSession) -> BackupSettingsModel:
    res = await db.execute(select(BackupSettingsModel).limit(1))
    row = res.scalar_one_or_none()
    if row is not None:
        return row
    row = BackupSettingsModel(id=1)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def _serialize_backup_json(snapshot: AppDataSync) -> str:
    payload = {
        "schema_version": "corenest-v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "members": snapshot.members,
        "categories": [c.model_dump() for c in snapshot.categories],
        "expenses": [e.model_dump() for e in snapshot.expenses],
    }
    return json.dumps(payload, indent=2)


def _upload_dropbox_sync(access_token: str, folder: str, filename: str, json_content: str) -> str:
    clean_folder = folder if folder.startswith("/") else f"/{folder or 'CoreNest'}"
    target_path = f"{clean_folder.rstrip('/')}/{filename}"
    req = urllib.request.Request(
        "https://content.dropboxapi.com/2/files/upload",
        data=json_content.encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/octet-stream",
            "Dropbox-API-Arg": json.dumps(
                {
                    "path": target_path,
                    "mode": "overwrite",
                    "autorename": False,
                    "mute": True,
                }
            ),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
            return body.get("path_display") or target_path
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:180]
        raise RuntimeError(f"Dropbox upload failed ({e.code}): {detail}")


def _upload_gdrive_sync(
    access_token: str, folder_id: str, filename: str, json_content: str
) -> str:
    boundary = f"corenest_{int(datetime.now(timezone.utc).timestamp())}"
    metadata: dict = {"name": filename, "mimeType": "application/json"}
    if folder_id.strip():
        metadata["parents"] = [folder_id.strip()]

    body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: application/json\r\n\r\n"
        f"{json_content}\r\n"
        f"--{boundary}--"
    ).encode("utf-8")

    req = urllib.request.Request(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
            return data.get("id") or "uploaded"
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:180]
        raise RuntimeError(f"Google Drive upload failed ({e.code}): {detail}")


def _upload_webdav_sync(
    webdav_url: str, username: str, password: str, filename: str, json_content: str
) -> str:
    parsed = urllib.parse.urlparse(webdav_url)
    if parsed.scheme not in ("http", "https"):
        raise RuntimeError("WebDAV URL must use http:// or https://")
    target_url = f"{webdav_url.rstrip('/')}/{filename}"
    headers = {"Content-Type": "application/json"}
    if username:
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    req = urllib.request.Request(
        target_url,
        data=json_content.encode("utf-8"),
        method="PUT",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=20):
            return target_url
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"WebDAV upload failed ({e.code})")


@router.get("/export/json")
async def export_json_backup(
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download a full CoreNest JSON backup (accessible to any signed-in user)."""
    snapshot = await fetch_app_data_snapshot(db)
    content = _serialize_backup_json(snapshot)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return Response(
        content=content,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="corenest_backup_{date_tag}.json"'
        },
    )


@router.get("/export/csv")
async def export_csv_transactions(
    category: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Download CoreNest transactions as CSV (accessible to any signed-in user)."""
    query = select(ExpenseModel).order_by(ExpenseModel.date.desc(), ExpenseModel.id.desc())
    if category and category != "all":
        query = query.where(ExpenseModel.category == category)
    rows = (await db.execute(query)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Type", "Description", "Category", "Payer", "Amount", "RecordedBy"])

    for e in rows:
        ymd = (e.date or "")[:10]
        if date_from and ymd < date_from:
            continue
        if date_to and ymd > date_to:
            continue
        tx_type = "Income" if float(e.amount) < 0 else "Expense"
        writer.writerow(
            [
                ymd,
                tx_type,
                e.desc or "",
                e.category,
                e.payer,
                f"{float(e.amount):.2f}",
                e.created_by_name or "",
            ]
        )

    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="corenest_transactions_{date_tag}.csv"'
        },
    )


@router.post("/import/json")
async def import_json_backup(
    payload: BackupJsonPayload,
    current_user: UserModel = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Restore a CoreNest JSON backup (supports corenest-v1 and legacy JSON)."""
    sync_payload = AppDataSync(
        members=payload.members,
        categories=payload.categories,
        expenses=payload.expenses,
    )
    return await sync_all_data(sync_payload, current_user=current_user, db=db)


@router.get("/settings", response_model=CloudBackupSettingsResponse)
async def get_backup_settings(
    current_user: UserModel = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    row = await _get_or_create_backup_settings(db)
    return CloudBackupSettingsResponse(
        dropbox_enabled=row.dropbox_enabled,
        dropbox_has_token=bool(row.dropbox_access_token),
        dropbox_folder=row.dropbox_folder,
        gdrive_enabled=row.gdrive_enabled,
        gdrive_has_token=bool(row.gdrive_access_token),
        gdrive_folder_id=row.gdrive_folder_id,
        webdav_enabled=row.webdav_enabled,
        webdav_url=row.webdav_url,
        webdav_username=row.webdav_username,
        webdav_has_password=bool(row.webdav_password),
        last_cloud_sync_at=row.last_cloud_sync_at,
        last_cloud_provider=row.last_cloud_provider,
    )


@router.put("/settings", response_model=CloudBackupSettingsResponse)
async def update_backup_settings(
    payload: CloudBackupSettingsPayload,
    current_user: UserModel = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    row = await _get_or_create_backup_settings(db)
    row.dropbox_folder = (payload.dropbox_folder or "/CoreNest").strip() or "/CoreNest"
    if payload.dropbox_access_token is not None and payload.dropbox_access_token != "":
        if payload.dropbox_access_token != "••••••••":
            row.dropbox_access_token = payload.dropbox_access_token.strip()
    elif payload.dropbox_access_token == "":
        row.dropbox_access_token = ""
    row.dropbox_enabled = bool(payload.dropbox_enabled and row.dropbox_access_token)

    row.gdrive_folder_id = (payload.gdrive_folder_id or "").strip()
    if payload.gdrive_access_token is not None and payload.gdrive_access_token != "":
        if payload.gdrive_access_token != "••••••••":
            row.gdrive_access_token = payload.gdrive_access_token.strip()
    elif payload.gdrive_access_token == "":
        row.gdrive_access_token = ""
    row.gdrive_enabled = bool(payload.gdrive_enabled and row.gdrive_access_token)

    row.webdav_url = (payload.webdav_url or "").strip()
    row.webdav_username = (payload.webdav_username or "").strip()
    if payload.webdav_password is not None and payload.webdav_password != "":
        if payload.webdav_password != "••••••••":
            row.webdav_password = payload.webdav_password
    elif payload.webdav_password == "":
        row.webdav_password = ""
    row.webdav_enabled = bool(payload.webdav_enabled and row.webdav_url)

    row.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    return await get_backup_settings(current_user=current_user, db=db)


@router.post("/cloud/push")
async def push_cloud_backup(
    payload: CloudPushRequest,
    current_user: UserModel = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    row = await _get_or_create_backup_settings(db)
    snapshot = await fetch_app_data_snapshot(db)
    json_content = _serialize_backup_json(snapshot)
    filename = f"corenest_backup_{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.json"

    try:
        if payload.provider == "dropbox":
            if not row.dropbox_access_token:
                raise HTTPException(status_code=400, detail="Dropbox Access Token is not configured.")
            display_path = await asyncio.to_thread(
                _upload_dropbox_sync,
                row.dropbox_access_token,
                row.dropbox_folder,
                filename,
                json_content,
            )
            detail = f"Uploaded to Dropbox: {display_path}"
            provider_label = f"Dropbox ({display_path})"

        elif payload.provider == "gdrive":
            if not row.gdrive_access_token:
                raise HTTPException(
                    status_code=400, detail="Google Drive OAuth Access Token is not configured."
                )
            file_id = await asyncio.to_thread(
                _upload_gdrive_sync,
                row.gdrive_access_token,
                row.gdrive_folder_id,
                filename,
                json_content,
            )
            detail = f"Uploaded to Google Drive (file ID: {file_id})"
            provider_label = f"Google Drive ({file_id})"

        else:
            if not row.webdav_url:
                raise HTTPException(status_code=400, detail="WebDAV / Nextcloud URL is not configured.")
            target_url = await asyncio.to_thread(
                _upload_webdav_sync,
                row.webdav_url,
                row.webdav_username,
                row.webdav_password,
                filename,
                json_content,
            )
            detail = f"Uploaded to WebDAV: {target_url}"
            provider_label = f"WebDAV ({target_url})"

        row.last_cloud_sync_at = datetime.now(timezone.utc).isoformat()
        row.last_cloud_provider = provider_label
        await db.commit()
        return {"status": "success", "detail": detail}
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=502, detail=str(err))


@router.get("/snapshots", response_model=List[SnapshotMeta])
async def list_server_snapshots(
    current_user: UserModel = Depends(require_admin),
):
    root = _backup_dir()
    out: List[SnapshotMeta] = []
    for p in sorted(root.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            raw = p.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            exp_count = len(parsed.get("expenses", [])) if isinstance(parsed, dict) else 0
            out.append(
                SnapshotMeta(
                    filename=p.name,
                    created_at=datetime.fromtimestamp(
                        p.stat().st_mtime, tz=timezone.utc
                    ).isoformat(),
                    size_bytes=p.stat().st_size,
                    expense_count=exp_count,
                )
            )
        except Exception:
            continue
    return out


@router.post("/snapshots", response_model=SnapshotMeta)
async def create_server_snapshot(
    current_user: UserModel = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    snapshot = await fetch_app_data_snapshot(db)
    content = _serialize_backup_json(snapshot)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    filename = f"corenest-snapshot-{stamp}.json"
    target = _safe_snapshot_path(filename)
    target.write_text(content, encoding="utf-8")
    return SnapshotMeta(
        filename=filename,
        created_at=datetime.now(timezone.utc).isoformat(),
        size_bytes=target.stat().st_size,
        expense_count=len(snapshot.expenses),
    )


@router.get("/snapshots/{filename}")
async def download_server_snapshot(
    filename: str,
    current_user: UserModel = Depends(require_admin),
):
    target = _safe_snapshot_path(filename)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return Response(
        content=target.read_text(encoding="utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{target.name}"'},
    )


@router.post("/snapshots/{filename}/restore")
async def restore_server_snapshot(
    filename: str,
    current_user: UserModel = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    target = _safe_snapshot_path(filename)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        parsed = BackupJsonPayload(**raw)
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"Invalid snapshot file: {err}")

    sync_payload = AppDataSync(
        members=parsed.members,
        categories=parsed.categories,
        expenses=parsed.expenses,
    )
    return await sync_all_data(sync_payload, current_user=current_user, db=db)


@router.delete("/snapshots/{filename}", status_code=status.HTTP_200_OK)
async def delete_server_snapshot(
    filename: str,
    current_user: UserModel = Depends(require_admin),
):
    target = _safe_snapshot_path(filename)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    target.unlink()
    return {"status": "deleted", "filename": target.name}
