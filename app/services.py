from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db import Database, utc_iso


APP_TIMEZONE_NAME = "Asia/Shanghai"

try:
    APP_TIMEZONE = ZoneInfo(APP_TIMEZONE_NAME)
except ZoneInfoNotFoundError:
    # Windows installations may not provide the IANA database. Shanghai has no DST.
    APP_TIMEZONE = timezone(timedelta(hours=8), name=APP_TIMEZONE_NAME)


STATUS_LABELS = {
    "pending": "待审核",
    "approved": "已借出",
    "overdue": "已逾期",
    "returned": "已归还",
    "rejected": "已驳回",
}

STATUS_FILTERS = (
    ("all", "全部"),
    ("pending", "待审核"),
    ("approved", "在借"),
    ("overdue", "已逾期"),
    ("returned", "已归还"),
    ("rejected", "已驳回"),
)

EFFECTIVE_STATUS_SQL = """
CASE
    WHEN l.status = 'approved' AND l.expected_return_at < ? THEN 'overdue'
    ELSE l.status
END
"""


class ServiceError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_requested_datetime(value: str) -> datetime:
    text = value.strip()
    if not text:
        raise ServiceError("请选择预计归还时间")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ServiceError("预计归还时间格式不正确") from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=APP_TIMEZONE)
    return parsed.astimezone(timezone.utc)


def format_utc_datetime(value: str | None) -> datetime:
    if not value:
        raise ValueError("Missing datetime")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class LendingService:
    def __init__(
        self,
        database: Database,
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.database = database
        self.clock = clock

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _event(
        self,
        connection: Any,
        loan_id: int,
        from_status: str | None,
        to_status: str,
        created_at: str,
        note: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO loan_events (
                loan_id, from_status, to_status, note, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (loan_id, from_status, to_status, note, created_at),
        )

    @staticmethod
    def _available_quantity(connection: Any, item: Any) -> int:
        reserved = connection.execute(
            """
            SELECT COALESCE(SUM(requested_quantity), 0)
            FROM loans
            WHERE item_id = ? AND status IN ('pending', 'approved')
            """,
            (item["id"],),
        ).fetchone()[0]
        return int(item["quantity"]) - int(reserved)

    def create_item(
        self,
        *,
        name: str,
        quantity: int,
        deposit_cents: int,
        requires_review: bool,
    ) -> int:
        name = name.strip()
        if not name:
            raise ServiceError("物品名称不能为空")
        if len(name) > 80:
            raise ServiceError("物品名称不能超过 80 个字符")
        if quantity <= 0:
            raise ServiceError("物品数量必须大于 0")
        if deposit_cents < 0:
            raise ServiceError("押金不能为负数")

        now = utc_iso(self._now())
        with self.database.transaction(immediate=True) as connection:
            cursor = connection.execute(
                """
                INSERT INTO items (
                    name, quantity, deposit_cents, requires_review,
                    active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    name,
                    quantity,
                    deposit_cents,
                    int(requires_review),
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def update_item(
        self,
        item_id: int,
        *,
        name: str,
        quantity: int,
        deposit_cents: int,
        requires_review: bool,
    ) -> None:
        name = name.strip()
        if not name:
            raise ServiceError("物品名称不能为空")
        if len(name) > 80:
            raise ServiceError("物品名称不能超过 80 个字符")
        if quantity <= 0:
            raise ServiceError("物品数量必须大于 0")
        if deposit_cents < 0:
            raise ServiceError("押金不能为负数")

        now = utc_iso(self._now())
        with self.database.transaction(immediate=True) as connection:
            item = connection.execute(
                "SELECT * FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            if item is None:
                raise ServiceError("物品不存在", status_code=404)

            reserved = connection.execute(
                """
                SELECT COALESCE(SUM(requested_quantity), 0)
                FROM loans
                WHERE item_id = ? AND status IN ('pending', 'approved')
                """,
                (item_id,),
            ).fetchone()[0]
            if quantity < reserved:
                raise ServiceError(
                    f"当前有 {reserved} 件已被待审核或在借记录占用，数量不能低于该值",
                    status_code=409,
                )

            connection.execute(
                """
                UPDATE items
                SET name = ?, quantity = ?, deposit_cents = ?,
                    requires_review = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    quantity,
                    deposit_cents,
                    int(requires_review),
                    now,
                    item_id,
                ),
            )

    def set_item_active(self, item_id: int, active: bool) -> None:
        now = utc_iso(self._now())
        with self.database.transaction(immediate=True) as connection:
            cursor = connection.execute(
                "UPDATE items SET active = ?, updated_at = ? WHERE id = ?",
                (int(active), now, item_id),
            )
            if cursor.rowcount == 0:
                raise ServiceError("物品不存在", status_code=404)

    def _item_select(self) -> str:
        return """
            SELECT
                i.*,
                i.quantity - COALESCE((
                    SELECT SUM(l.requested_quantity)
                    FROM loans l
                    WHERE l.item_id = i.id
                      AND l.status IN ('pending', 'approved')
                ), 0) AS available_quantity,
                COALESCE((
                    SELECT SUM(l.requested_quantity)
                    FROM loans l
                    WHERE l.item_id = i.id AND l.status = 'approved'
                ), 0) AS borrowed_quantity
            FROM items i
        """

    def list_items(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        sql = self._item_select()
        if active_only:
            sql += " WHERE i.active = 1"
        sql += " ORDER BY i.active DESC, i.created_at ASC, i.id ASC"
        with self.database.transaction() as connection:
            return [dict(row) for row in connection.execute(sql).fetchall()]

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        sql = self._item_select() + " WHERE i.id = ?"
        with self.database.transaction() as connection:
            row = connection.execute(sql, (item_id,)).fetchone()
            return dict(row) if row else None

    def create_loan(
        self,
        *,
        item_id: int,
        borrower_name: str,
        phone: str,
        quantity: int,
        expected_return_at: str,
    ) -> dict[str, Any]:
        borrower_name = borrower_name.strip()
        phone = phone.strip()
        if not borrower_name:
            raise ServiceError("请填写借用居民姓名")
        if len(borrower_name) > 50:
            raise ServiceError("姓名不能超过 50 个字符")
        if not re.fullmatch(r"[0-9+\-\s]{5,30}", phone):
            raise ServiceError("请填写有效的联系电话（5 至 30 位）")
        if quantity <= 0:
            raise ServiceError("借用数量必须大于 0")

        expected = parse_requested_datetime(expected_return_at)
        now = self._now()
        if expected <= now:
            raise ServiceError("预计归还时间必须晚于当前时间", status_code=409)

        now_text = utc_iso(now)
        expected_text = utc_iso(expected)

        with self.database.transaction(immediate=True) as connection:
            item = connection.execute(
                "SELECT * FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            if item is None:
                raise ServiceError("物品不存在", status_code=404)
            if not item["active"]:
                raise ServiceError("该物品已停用，不能再提交借用申请", status_code=409)

            available = self._available_quantity(connection, item)
            if available <= 0:
                raise ServiceError("库存不足，当前最多还可借 0 件", status_code=409)
            if quantity > available:
                raise ServiceError(
                    f"库存不足，当前最多还可借 {available} 件",
                    status_code=409,
                )

            status = "pending" if item["requires_review"] else "approved"
            borrowed_at = None if status == "pending" else now_text
            cursor = connection.execute(
                """
                INSERT INTO loans (
                    item_id, item_name_snapshot, deposit_cents_snapshot,
                    borrower_name, phone, requested_quantity,
                    expected_return_at, status, borrowed_at,
                    returned_at, rejection_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    item_id,
                    item["name"],
                    item["deposit_cents"],
                    borrower_name,
                    phone,
                    quantity,
                    expected_text,
                    status,
                    borrowed_at,
                    now_text,
                    now_text,
                ),
            )
            loan_id = int(cursor.lastrowid)
            self._event(
                connection,
                loan_id,
                None,
                status,
                now_text,
                "居民提交借用申请" if status == "pending" else "免审核物品直接借出",
            )
            return {"id": loan_id, "status": status}

    def approve_loan(self, loan_id: int) -> None:
        now = self._now()
        now_text = utc_iso(now)
        with self.database.transaction(immediate=True) as connection:
            loan = connection.execute(
                "SELECT * FROM loans WHERE id = ?", (loan_id,)
            ).fetchone()
            if loan is None:
                raise ServiceError("借用记录不存在", status_code=404)
            if loan["status"] != "pending":
                raise ServiceError("只有待审核记录可以审核通过", status_code=409)
            if format_utc_datetime(loan["expected_return_at"]) <= now:
                raise ServiceError("预计归还时间已过，不能通过审核", status_code=409)

            item = connection.execute(
                "SELECT * FROM items WHERE id = ?", (loan["item_id"],)
            ).fetchone()
            if item is None:
                raise ServiceError("关联物品不存在", status_code=409)

            reserved_by_others = connection.execute(
                """
                SELECT COALESCE(SUM(requested_quantity), 0)
                FROM loans
                WHERE item_id = ?
                  AND status IN ('pending', 'approved')
                  AND id != ?
                """,
                (loan["item_id"], loan_id),
            ).fetchone()[0]
            if int(item["quantity"]) - int(reserved_by_others) < int(
                loan["requested_quantity"]
            ):
                raise ServiceError("库存不足，无法通过该申请", status_code=409)

            connection.execute(
                """
                UPDATE loans
                SET status = 'approved', borrowed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_text, now_text, loan_id),
            )
            self._event(
                connection,
                loan_id,
                "pending",
                "approved",
                now_text,
                "管理员审核通过并办理借出",
            )

    def reject_loan(self, loan_id: int, reason: str = "") -> None:
        reason = reason.strip()
        if len(reason) > 300:
            raise ServiceError("驳回原因不能超过 300 个字符")
        now_text = utc_iso(self._now())
        with self.database.transaction(immediate=True) as connection:
            loan = connection.execute(
                "SELECT status FROM loans WHERE id = ?", (loan_id,)
            ).fetchone()
            if loan is None:
                raise ServiceError("借用记录不存在", status_code=404)
            if loan["status"] != "pending":
                raise ServiceError("只有待审核记录可以驳回", status_code=409)
            connection.execute(
                """
                UPDATE loans
                SET status = 'rejected', rejection_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason or None, now_text, loan_id),
            )
            self._event(
                connection,
                loan_id,
                "pending",
                "rejected",
                now_text,
                reason or "管理员驳回申请",
            )

    def return_loan(self, loan_id: int) -> None:
        now_text = utc_iso(self._now())
        with self.database.transaction(immediate=True) as connection:
            loan = connection.execute(
                "SELECT status FROM loans WHERE id = ?", (loan_id,)
            ).fetchone()
            if loan is None:
                raise ServiceError("借用记录不存在", status_code=404)
            if loan["status"] != "approved":
                raise ServiceError("只有已借出记录可以办理归还", status_code=409)
            connection.execute(
                """
                UPDATE loans
                SET status = 'returned', returned_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_text, now_text, loan_id),
            )
            self._event(
                connection,
                loan_id,
                "approved",
                "returned",
                now_text,
                "物品已归还",
            )

    def dashboard_stats(self) -> dict[str, int]:
        now = utc_iso(self._now())
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'approved'
                        THEN requested_quantity ELSE 0 END), 0) AS in_borrow,
                    COALESCE(SUM(CASE WHEN status = 'approved'
                        AND expected_return_at < ? THEN 1 ELSE 0 END), 0)
                        AS overdue,
                    COALESCE(SUM(CASE WHEN status = 'pending'
                        THEN 1 ELSE 0 END), 0) AS pending
                FROM loans
                """,
                (now,),
            ).fetchone()
            return {key: int(row[key]) for key in row.keys()}

    def _loan_query_parts(
        self,
        *,
        now: str,
        search: str,
        status: str,
    ) -> tuple[str, str, list[Any]]:
        search = search.strip()
        conditions = ["1 = 1"]
        params: list[Any] = []

        if search:
            like = f"%{search}%"
            conditions.append(
                """
                (l.borrower_name LIKE ? OR l.phone LIKE ?
                 OR l.item_name_snapshot LIKE ?)
                """
            )
            params.extend([like, like, like])

        if status == "pending":
            conditions.append("l.status = 'pending'")
        elif status == "approved":
            conditions.append(
                "l.status = 'approved' AND l.expected_return_at >= ?"
            )
            params.append(now)
        elif status == "overdue":
            conditions.append(
                "l.status = 'approved' AND l.expected_return_at < ?"
            )
            params.append(now)
        elif status in {"returned", "rejected"}:
            conditions.append("l.status = ?")
            params.append(status)

        where = " WHERE " + " AND ".join(conditions)
        from_sql = " FROM loans l JOIN items i ON i.id = l.item_id"
        return where, from_sql, params

    def list_loans(
        self,
        *,
        search: str = "",
        status: str = "all",
        page: int = 1,
        per_page: int = 10,
    ) -> dict[str, Any]:
        page = max(page, 1)
        per_page = min(max(per_page, 1), 100)
        now = utc_iso(self._now())
        where, from_sql, params = self._loan_query_parts(
            now=now, search=search, status=status
        )

        with self.database.transaction() as connection:
            total = connection.execute(
                "SELECT COUNT(*)" + from_sql + where, params
            ).fetchone()[0]
            pages = max(1, math.ceil(total / per_page))
            page = min(page, pages)
            offset = (page - 1) * per_page
            rows = connection.execute(
                f"""
                SELECT l.*, i.active AS item_active,
                       {EFFECTIVE_STATUS_SQL} AS effective_status
                {from_sql}
                {where}
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT ? OFFSET ?
                """,
                [now, *params, per_page, offset],
            ).fetchall()

            status_counts = self._status_counts(
                connection, now=now, search=search
            )

        return {
            "items": [dict(row) for row in rows],
            "total": int(total),
            "page": page,
            "pages": pages,
            "per_page": per_page,
            "status_counts": status_counts,
        }

    def _status_counts(
        self,
        connection: Any,
        *,
        now: str,
        search: str,
    ) -> dict[str, int]:
        where, from_sql, params = self._loan_query_parts(
            now=now, search=search, status="all"
        )
        row = connection.execute(
            f"""
            SELECT
                COUNT(*) AS all_count,
                COALESCE(SUM(CASE WHEN l.status = 'pending'
                    THEN 1 ELSE 0 END), 0) AS pending,
                COALESCE(SUM(CASE WHEN l.status = 'approved'
                    AND l.expected_return_at >= ? THEN 1 ELSE 0 END), 0)
                    AS approved,
                COALESCE(SUM(CASE WHEN l.status = 'approved'
                    AND l.expected_return_at < ? THEN 1 ELSE 0 END), 0)
                    AS overdue,
                COALESCE(SUM(CASE WHEN l.status = 'returned'
                    THEN 1 ELSE 0 END), 0) AS returned,
                COALESCE(SUM(CASE WHEN l.status = 'rejected'
                    THEN 1 ELSE 0 END), 0) AS rejected
            {from_sql}
            {where}
            """,
            [now, now, *params],
        ).fetchone()
        return {
            "all": int(row["all_count"]),
            "pending": int(row["pending"]),
            "approved": int(row["approved"]),
            "overdue": int(row["overdue"]),
            "returned": int(row["returned"]),
            "rejected": int(row["rejected"]),
        }

    def all_loans_for_export(
        self,
        *,
        search: str = "",
        status: str = "all",
    ) -> list[dict[str, Any]]:
        now = utc_iso(self._now())
        where, from_sql, params = self._loan_query_parts(
            now=now, search=search, status=status
        )
        with self.database.transaction() as connection:
            rows = connection.execute(
                f"""
                SELECT l.*,
                       {EFFECTIVE_STATUS_SQL} AS effective_status
                {from_sql}
                {where}
                ORDER BY l.created_at DESC, l.id DESC
                """,
                [now, *params],
            ).fetchall()
            return [dict(row) for row in rows]

    def get_loan(self, loan_id: int) -> dict[str, Any] | None:
        now = utc_iso(self._now())
        with self.database.transaction() as connection:
            row = connection.execute(
                f"""
                SELECT l.*, i.active AS item_active, i.quantity AS item_quantity,
                       {EFFECTIVE_STATUS_SQL} AS effective_status
                FROM loans l
                JOIN items i ON i.id = l.item_id
                WHERE l.id = ?
                """,
                (now, loan_id),
            ).fetchone()
            if row is None:
                return None
            loan = dict(row)
            loan["events"] = [
                dict(event)
                for event in connection.execute(
                    """
                    SELECT * FROM loan_events
                    WHERE loan_id = ?
                    ORDER BY created_at ASC, id ASC
                    """,
                    (loan_id,),
                ).fetchall()
            ]
            return loan


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)

