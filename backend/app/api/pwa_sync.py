import time
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.auth_deps import get_current_user
from backend.app.database import get_db
from backend.app.models import CategoryModel, ExpenseModel, MemberModel, UserModel
from backend.app.schemas import (
    AppDataSync,
    CategoryBase,
    ExpenseBase,
    PwaSyncRequest,
    PwaSyncResponse,
)

router = APIRouter(prefix="/api/pwa", tags=["PWA Sync"])


async def fetch_app_data_snapshot(db: AsyncSession) -> AppDataSync:
    members_res = await db.execute(
        select(MemberModel).order_by(MemberModel.sort_order.asc(), MemberModel.id.asc())
    )
    members = [m.name for m in members_res.scalars().all()]

    categories_res = await db.execute(
        select(CategoryModel).order_by(CategoryModel.sort_order.asc(), CategoryModel.id.asc())
    )
    categories = [
        CategoryBase(
            name=c.name,
            icon=c.icon,
            color=c.color,
            sort_order=c.sort_order,
        )
        for c in categories_res.scalars().all()
    ]

    expenses_res = await db.execute(
        select(ExpenseModel).order_by(ExpenseModel.date.desc(), ExpenseModel.id.desc())
    )
    expenses = [
        ExpenseBase(
            id=e.id,
            desc=e.desc or "",
            amount=e.amount,
            payer=e.payer,
            category=e.category,
            date=e.date,
            created_by_user_id=e.created_by_user_id,
            created_by_name=e.created_by_name,
        )
        for e in expenses_res.scalars().all()
    ]

    return AppDataSync(members=members, categories=categories, expenses=expenses)


@router.post("/sync", response_model=PwaSyncResponse)
async def sync_pwa_outbox(
    payload: PwaSyncRequest,
    current_user: UserModel = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Apply queued offline PWA mutations idempotently and return the latest household state."""
    synced_ids: list[str] = []
    skipped_reasons: list[str] = []

    try:
        for mut in payload.mutations:
            if mut.action == "create":
                existing_mut = (
                    await db.execute(
                        select(ExpenseModel).where(
                            ExpenseModel.client_mutation_id == mut.mutation_id
                        )
                    )
                ).scalar_one_or_none()
                if existing_mut is not None:
                    synced_ids.append(mut.mutation_id)
                    continue

                if mut.amount is None or not mut.payer or not mut.category or not mut.date:
                    skipped_reasons.append(
                        f"Skipped incomplete create mutation {mut.mutation_id}"
                    )
                    synced_ids.append(mut.mutation_id)
                    continue

                exp_id = mut.expense_id if mut.expense_id else int(time.time() * 1000)
                while (
                    await db.execute(
                        select(ExpenseModel.id).where(ExpenseModel.id == exp_id)
                    )
                ).scalar_one_or_none() is not None:
                    exp_id += 1

                clean_desc = (mut.desc or "").strip() or mut.category
                db.add(
                    ExpenseModel(
                        id=exp_id,
                        desc=clean_desc,
                        amount=float(mut.amount),
                        payer=mut.payer,
                        category=mut.category,
                        date=mut.date,
                        created_by_user_id=current_user.id,
                        created_by_name=current_user.display_name,
                        client_mutation_id=mut.mutation_id,
                    )
                )
                await db.flush()
                synced_ids.append(mut.mutation_id)

            elif mut.action == "update":
                if mut.expense_id is None:
                    skipped_reasons.append(f"Missing expense_id for update {mut.mutation_id}")
                    synced_ids.append(mut.mutation_id)
                    continue

                target = (
                    await db.execute(
                        select(ExpenseModel).where(ExpenseModel.id == mut.expense_id)
                    )
                ).scalar_one_or_none()
                if target is None:
                    skipped_reasons.append(
                        f"Transaction #{mut.expense_id} no longer exists"
                    )
                    synced_ids.append(mut.mutation_id)
                    continue

                if (
                    current_user.role != "admin"
                    and target.created_by_user_id != current_user.id
                ):
                    skipped_reasons.append(
                        f"Permission denied updating transaction #{mut.expense_id}"
                    )
                    synced_ids.append(mut.mutation_id)
                    continue

                if mut.category:
                    target.category = mut.category
                if mut.desc is not None:
                    target.desc = mut.desc.strip() or target.category
                if mut.amount is not None:
                    target.amount = float(mut.amount)
                if mut.payer:
                    target.payer = mut.payer
                if mut.date:
                    target.date = mut.date
                synced_ids.append(mut.mutation_id)

            elif mut.action == "delete":
                if mut.expense_id is None:
                    synced_ids.append(mut.mutation_id)
                    continue

                target = (
                    await db.execute(
                        select(ExpenseModel).where(ExpenseModel.id == mut.expense_id)
                    )
                ).scalar_one_or_none()
                if target is None:
                    synced_ids.append(mut.mutation_id)
                    continue

                if (
                    current_user.role != "admin"
                    and target.created_by_user_id != current_user.id
                ):
                    skipped_reasons.append(
                        f"Permission denied deleting transaction #{mut.expense_id}"
                    )
                    synced_ids.append(mut.mutation_id)
                    continue

                await db.delete(target)
                synced_ids.append(mut.mutation_id)

        await db.commit()
        snapshot = await fetch_app_data_snapshot(db)
        return PwaSyncResponse(
            status="success",
            synced_mutation_ids=synced_ids,
            skipped_reasons=skipped_reasons,
            synced_at=datetime.now(timezone.utc).isoformat(),
            data=snapshot,
        )
    except Exception as err:
        await db.rollback()
        raise HTTPException(status_code=500, detail=f"PWA sync failed: {str(err)}")
