from __future__ import annotations

import csv
import io
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.db import Database
from app.services import (
    APP_TIMEZONE,
    STATUS_FILTERS,
    LendingService,
    ServiceError,
    format_utc_datetime,
    status_label,
    utc_now,
)


BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

NOTICES = {
    "item_created": "物品已录入",
    "item_updated": "物品设置已更新",
    "item_activated": "物品已启用",
    "item_deactivated": "物品已停用，新申请已关闭，历史记录已保留",
    "approved": "审核已通过，借用记录已转为已借出",
    "rejected": "申请已驳回，占用数量已释放",
    "returned": "归还完成，物品库存已恢复",
}


def money_to_cents(value: str) -> int:
    try:
        amount = Decimal(value.strip() or "0")
    except InvalidOperation as exc:
        raise ServiceError("押金金额格式不正确") from exc
    if not amount.is_finite() or amount < 0:
        raise ServiceError("押金不能为负数")
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def safe_next(value: str | None, fallback: str) -> str:
    if value and value.startswith("/admin") and "\r" not in value and "\n" not in value:
        return value
    return fallback


def redirect_with_notice(path: str, key: str) -> RedirectResponse:
    separator = "&" if "?" in path else "?"
    return RedirectResponse(
        f"{path}{separator}notice={quote(key)}",
        status_code=303,
    )


def redirect_with_error(path: str, message: str) -> RedirectResponse:
    separator = "&" if "?" in path else "?"
    return RedirectResponse(
        f"{path}{separator}error={quote(message)}",
        status_code=303,
    )


def create_app(
    *,
    database_path: str | Path | None = None,
    clock: Callable[[], datetime] = utc_now,
    seed_examples: bool = True,
) -> FastAPI:
    db_path = Path(
        database_path
        or os.environ.get(
            "DATABASE_PATH",
            BASE_DIR / "community_tools.db",
        )
    )
    database = Database(db_path, seed_examples=seed_examples)
    service = LendingService(database, clock=clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        yield

    app = FastAPI(
        title="邻里工具借还站",
        description="社区共享工具借用登记与库存管理系统",
        lifespan=lifespan,
    )
    app.state.database = database
    app.state.service = service
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.filters["local_datetime"] = lambda value: (
        format_utc_datetime(value).astimezone(APP_TIMEZONE).strftime("%Y-%m-%d %H:%M")
        if value
        else "—"
    )
    templates.env.filters["money"] = lambda cents: f"¥{int(cents or 0) / 100:,.2f}"
    templates.env.filters["status_label"] = status_label
    templates.env.globals["STATUS_FILTERS"] = STATUS_FILTERS
    templates.env.globals["NOTICES"] = NOTICES

    def render(
        request: Request,
        template_name: str,
        context: dict | None = None,
        *,
        status_code: int = 200,
    ) -> HTMLResponse:
        payload = {
            "request": request,
            "notice": NOTICES.get(request.query_params.get("notice", "")),
            "error": request.query_params.get("error"),
        }
        if context:
            payload.update(context)
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context=payload,
            status_code=status_code,
        )

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> HTMLResponse:
        return render(
            request,
            "index.html",
            {
                "stats": service.dashboard_stats(),
                "items": service.list_items(active_only=True),
                "now_local": service._now().astimezone(APP_TIMEZONE),
            },
        )

    @app.get("/borrow/{item_id}", response_class=HTMLResponse)
    def borrow_form(request: Request, item_id: int) -> HTMLResponse:
        item = service.get_item(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="物品不存在")
        return render(
            request,
            "borrow.html",
            {
                "item": item,
                "min_datetime": service._now()
                .astimezone(APP_TIMEZONE)
                .strftime("%Y-%m-%dT%H:%M"),
            },
            status_code=200 if item["active"] else 410,
        )

    @app.post("/loans")
    def submit_loan(
        item_id: int = Form(...),
        borrower_name: str = Form(...),
        phone: str = Form(...),
        quantity: int = Form(...),
        expected_return_at: str = Form(...),
    ) -> RedirectResponse:
        try:
            result = service.create_loan(
                item_id=item_id,
                borrower_name=borrower_name,
                phone=phone,
                quantity=quantity,
                expected_return_at=expected_return_at,
            )
        except ServiceError as exc:
            item = service.get_item(item_id)
            if item is None:
                raise HTTPException(status_code=409, detail=exc.message) from exc
            return RedirectResponse(
                f"/borrow/{item_id}?error={quote(exc.message)}",
                status_code=303,
            )
        return RedirectResponse(
            f"/borrow/success/{result['id']}",
            status_code=303,
        )

    @app.get("/borrow/success/{loan_id}", response_class=HTMLResponse)
    def borrow_success(request: Request, loan_id: int) -> HTMLResponse:
        loan = service.get_loan(loan_id)
        if loan is None:
            raise HTTPException(status_code=404, detail="借用记录不存在")
        return render(request, "success.html", {"loan": loan})

    @app.get("/admin")
    def admin_home() -> RedirectResponse:
        return RedirectResponse("/admin/loans", status_code=303)

    @app.get("/admin/items", response_class=HTMLResponse)
    def admin_items(request: Request) -> HTMLResponse:
        return render(
            request,
            "admin_items.html",
            {"items": service.list_items()},
        )

    @app.post("/admin/items")
    def create_item(
        name: str = Form(...),
        quantity: int = Form(...),
        deposit: str = Form("0"),
        requires_review: str | None = Form(None),
    ) -> RedirectResponse:
        try:
            service.create_item(
                name=name,
                quantity=quantity,
                deposit_cents=money_to_cents(deposit),
                requires_review=bool(requires_review),
            )
        except ServiceError as exc:
            return redirect_with_error("/admin/items", exc.message)
        return redirect_with_notice("/admin/items", "item_created")

    @app.post("/admin/items/{item_id}/edit")
    def edit_item(
        item_id: int,
        name: str = Form(...),
        quantity: int = Form(...),
        deposit: str = Form("0"),
        requires_review: str | None = Form(None),
    ) -> RedirectResponse:
        try:
            service.update_item(
                item_id,
                name=name,
                quantity=quantity,
                deposit_cents=money_to_cents(deposit),
                requires_review=bool(requires_review),
            )
        except ServiceError as exc:
            return redirect_with_error("/admin/items", exc.message)
        return redirect_with_notice("/admin/items", "item_updated")

    @app.post("/admin/items/{item_id}/toggle")
    def toggle_item(
        item_id: int,
        active: str = Form(...),
    ) -> RedirectResponse:
        should_activate = active == "1"
        try:
            service.set_item_active(item_id, should_activate)
        except ServiceError as exc:
            return redirect_with_error("/admin/items", exc.message)
        key = "item_activated" if should_activate else "item_deactivated"
        return redirect_with_notice("/admin/items", key)

    @app.get("/admin/loans", response_class=HTMLResponse)
    def admin_loans(
        request: Request,
        q: str = Query("", max_length=100),
        status: str = Query("all"),
        page: int = Query(1, ge=1),
    ) -> HTMLResponse:
        valid_statuses = {key for key, _ in STATUS_FILTERS}
        if status not in valid_statuses:
            status = "all"
        result = service.list_loans(search=q, status=status, page=page)

        def page_url(target_page: int) -> str:
            return "/admin/loans?" + urlencode(
                {"q": q, "status": status, "page": target_page}
            )

        def filter_url(target_status: str) -> str:
            return "/admin/loans?" + urlencode(
                {"q": q, "status": target_status, "page": 1}
            )

        export_url = "/admin/loans/export.csv?" + urlencode(
            {"q": q, "status": status}
        )
        current_path = "/admin/loans?" + urlencode(
            {"q": q, "status": status, "page": result["page"]}
        )
        return render(
            request,
            "admin_loans.html",
            {
                **result,
                "q": q,
                "status": status,
                "page_url": page_url,
                "filter_url": filter_url,
                "export_url": export_url,
                "current_path": current_path,
            },
        )

    @app.get("/admin/loans/export.csv")
    def export_loans(
        q: str = Query("", max_length=100),
        status: str = Query("all"),
    ) -> StreamingResponse:
        valid_statuses = {key for key, _ in STATUS_FILTERS}
        if status not in valid_statuses:
            status = "all"
        loans = service.all_loans_for_export(search=q, status=status)

        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(
            [
                "登记编号",
                "物品",
                "数量",
                "借用居民",
                "联系电话",
                "押金（元）",
                "状态",
                "预计归还时间（UTC）",
                "申请时间（UTC）",
                "借出时间（UTC）",
                "归还时间（UTC）",
                "驳回原因",
            ]
        )
        for loan in loans:
            writer.writerow(
                [
                    f"JY{loan['id']:06d}",
                    loan["item_name_snapshot"],
                    loan["requested_quantity"],
                    loan["borrower_name"],
                    loan["phone"],
                    f"{loan['deposit_cents_snapshot'] / 100:.2f}",
                    status_label(loan["effective_status"]),
                    loan["expected_return_at"],
                    loan["created_at"],
                    loan["borrowed_at"] or "",
                    loan["returned_at"] or "",
                    loan["rejection_reason"] or "",
                ]
            )

        content = "\ufeff" + output.getvalue()
        filename = f"借用明细-{datetime.now(timezone.utc):%Y%m%d}.csv"
        encoded_filename = quote(filename)
        return StreamingResponse(
            iter([content.encode("utf-8")]),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=\"loans.csv\"; "
                    f"filename*=UTF-8''{encoded_filename}"
                )
            },
        )

    @app.get("/admin/loans/{loan_id}", response_class=HTMLResponse)
    def loan_detail(request: Request, loan_id: int) -> HTMLResponse:
        loan = service.get_loan(loan_id)
        if loan is None:
            raise HTTPException(status_code=404, detail="借用记录不存在")
        return render(
            request,
            "admin_loan_detail.html",
            {
                "loan": loan,
                "current_path": f"/admin/loans/{loan_id}",
            },
        )

    @app.post("/admin/loans/{loan_id}/approve")
    def approve_loan(
        loan_id: int,
        next_path: str = Form("/admin/loans", alias="next"),
    ) -> RedirectResponse:
        target = safe_next(next_path, "/admin/loans")
        try:
            service.approve_loan(loan_id)
        except ServiceError as exc:
            return redirect_with_error(target, exc.message)
        return redirect_with_notice(target, "approved")

    @app.post("/admin/loans/{loan_id}/reject")
    def reject_loan(
        loan_id: int,
        rejection_reason: str = Form(""),
        next_path: str = Form("/admin/loans", alias="next"),
    ) -> RedirectResponse:
        target = safe_next(next_path, "/admin/loans")
        try:
            service.reject_loan(loan_id, rejection_reason)
        except ServiceError as exc:
            return redirect_with_error(target, exc.message)
        return redirect_with_notice(target, "rejected")

    @app.post("/admin/loans/{loan_id}/return")
    def return_loan(
        loan_id: int,
        next_path: str = Form("/admin/loans", alias="next"),
    ) -> RedirectResponse:
        target = safe_next(next_path, "/admin/loans")
        try:
            service.return_loan(loan_id)
        except ServiceError as exc:
            return redirect_with_error(target, exc.message)
        return redirect_with_notice(target, "returned")

    @app.exception_handler(404)
    def not_found(request: Request, exc: HTTPException) -> HTMLResponse:
        return render(
            request,
            "404.html",
            {"detail": exc.detail},
            status_code=404,
        )

    return app


app = create_app()

