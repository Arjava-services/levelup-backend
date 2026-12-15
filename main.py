from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from sqlalchemy import Table, delete, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import engine, get_db, metadata

TABLES = [
    "admin_campuses",
    "admin_users",
    "attendance",
    "belt_class_attendance",
    "belt_class_enrollments",
    "belt_classes",
    "belt_parent_feedbacks",
    "belt_parent_report_access_logs",
    "belt_sprint_lessons",
    "belt_sprints",
    "belt_weekly_reports",
    "belts",
    "camp_teachers",
    "camp_transfer_alerts",
    "camp_weekly_parent_feedbacks",
    "camps",
    "campus_calendar_settings",
    "campuses",
    "class_sprint_lessons",
    "class_sprints",
    "daily_report_drafts",
    "daily_reports",
    "device_geofence_logs",
    "family_availabilities",
    "internal_notes",
    "invalid_access_logs",
    "makeup_sessions",
    "parent_belt_credentials",
    "parent_camp_credentials",
    "parent_feedbacks",
    "parent_report_access_logs",
    "parent_weekly_report_access_logs",
    "parents",
    "partner_class_enrollments",
    "partner_parent_feedbacks",
    "partner_parent_report_access_logs",
    "partner_reports",
    "report_attachments",
    "report_gallery_photos",
    "report_timeline_moments",
    "school_devices",
    "student_belt_progress",
    "student_enrollments",
    "students",
    "taptime_payroll_settings",
    "weekly_reports",
    "weekly_student_comments",
]


def serialize_row(row: Any) -> dict[str, Any]:
    data = dict(row._mapping)
    for key, val in data.items():
        if isinstance(val, (datetime, date)):
            data[key] = val.isoformat()
        elif isinstance(val, Decimal):
            data[key] = float(val)
    return jsonable_encoder(data)


def get_primary_key_column(table: Table):
    pk_cols = list(table.primary_key.columns)
    if not pk_cols:
        return None
    return pk_cols[0]


def create_table_router(table_name: str, table: Table) -> APIRouter:
    router = APIRouter(prefix=f"/api/{table_name}", tags=[table_name])
    pk_col = get_primary_key_column(table)

    @router.get("")
    def list_items(
        skip: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=500),
        db: Session = Depends(get_db),
    ):
        stmt = select(table).offset(skip).limit(limit)
        rows = db.execute(stmt).fetchall()
        return {
            "table": table_name,
            "skip": skip,
            "limit": limit,
            "count": len(rows),
            "data": [serialize_row(r) for r in rows],
        }

    @router.post("", status_code=201)
    def create_item(payload: dict[str, Any], db: Session = Depends(get_db)):
        valid_cols = {c.name for c in table.columns}
        filtered = {k: v for k, v in payload.items() if k in valid_cols}
        if not filtered:
            raise HTTPException(status_code=400, detail="No valid columns provided")
        try:
            result = db.execute(insert(table).values(**filtered))
            db.commit()
            inserted_id = result.inserted_primary_key[0] if result.inserted_primary_key else None
            return {"message": "Created", "id": inserted_id, "data": filtered}
        except SQLAlchemyError as e:
            db.rollback()
            raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    if pk_col is not None:

        @router.get("/{item_id}")
        def get_item(item_id: str, db: Session = Depends(get_db)):
            row = db.execute(select(table).where(pk_col == item_id)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"{table_name} item not found")
            return serialize_row(row)

        @router.put("/{item_id}")
        def update_item(item_id: str, payload: dict[str, Any], db: Session = Depends(get_db)):
            valid_cols = {c.name for c in table.columns if c.name != pk_col.name}
            filtered = {k: v for k, v in payload.items() if k in valid_cols}
            if not filtered:
                raise HTTPException(status_code=400, detail="No valid columns provided to update")
            try:
                result = db.execute(update(table).where(pk_col == item_id).values(**filtered))
                db.commit()
                if result.rowcount == 0:
                    raise HTTPException(status_code=404, detail=f"{table_name} item not found")
                return {"message": "Updated", "id": item_id}
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

        @router.delete("/{item_id}")
        def delete_item(item_id: str, db: Session = Depends(get_db)):
            try:
                result = db.execute(delete(table).where(pk_col == item_id))
                db.commit()
                if result.rowcount == 0:
                    raise HTTPException(status_code=404, detail=f"{table_name} item not found")
                return {"message": "Deleted", "id": item_id}
            except SQLAlchemyError as e:
                db.rollback()
                raise HTTPException(status_code=400, detail=str(e.orig) if hasattr(e, "orig") else str(e))

    return router


@asynccontextmanager
async def lifespan(app: FastAPI):
    metadata.reflect(bind=engine, only=TABLES)
    for table_name in TABLES:
        if table_name in metadata.tables:
            router = create_table_router(table_name, metadata.tables[table_name])
            app.include_router(router)
    yield


app = FastAPI(
    title="LevelUp Academy API",
    description="Python FastAPI REST API for levelup_academy MySQL tables",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health", tags=["system"])
def health_check():
    return {"status": "ok", "database": "levelup_academy"}


@app.get("/api/tables", tags=["system"])
def list_tables():
    return {
        "configured_tables": len(TABLES),
        "loaded_tables": sorted(list(metadata.tables.keys())),
    }
