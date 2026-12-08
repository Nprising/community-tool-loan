from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.services import LendingService, ServiceError


def create_item(service: LendingService, *, quantity: int = 1, review: bool = True) -> int:
    return service.create_item(
        name="测试电钻",
        quantity=quantity,
        deposit_cents=10000,
        requires_review=review,
    )


def borrow(
    service: LendingService,
    item_id: int,
    *,
    quantity: int = 1,
    name: str = "测试居民",
    expected: str = "2026-01-02T08:00:00+00:00",
):
    return service.create_loan(
        item_id=item_id,
        borrower_name=name,
        phone="13800000000",
        quantity=quantity,
        expected_return_at=expected,
    )


def test_sequential_overborrow_is_rejected_and_inventory_is_unchanged(service):
    item_id = create_item(service, quantity=2)
    borrow(service, item_id, quantity=2)

    with pytest.raises(ServiceError, match="库存不足"):
        borrow(service, item_id, quantity=1)

    item = service.get_item(item_id)
    assert item is not None
    assert item["available_quantity"] == 0
    assert len(service.list_loans()["items"]) == 1


def test_concurrent_requests_cannot_overborrow(service):
    item_id = create_item(service, quantity=1)
    barrier = Barrier(2)

    def attempt(index: int):
        barrier.wait(timeout=5)
        try:
            result = borrow(service, item_id, name=f"并发居民{index}")
            return "ok", result["id"]
        except ServiceError as exc:
            return "error", exc.message

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, (1, 2)))

    assert sum(result[0] == "ok" for result in results) == 1
    assert sum(result[0] == "error" for result in results) == 1

    item = service.get_item(item_id)
    assert item is not None
    assert item["available_quantity"] == 0
    assert service.list_loans()["total"] == 1


def test_zero_quantity_is_rejected_for_item_and_loan(service):
    with pytest.raises(ServiceError, match="物品数量必须大于 0"):
        create_item(service, quantity=0)

    item_id = create_item(service, quantity=1)
    with pytest.raises(ServiceError, match="借用数量必须大于 0"):
        borrow(service, item_id, quantity=0)
    assert service.get_item(item_id)["available_quantity"] == 1


def test_return_time_before_borrow_time_is_rejected(service, clock):
    item_id = create_item(service)
    before_now = "2026-01-01T23:49:00+00:00"

    with pytest.raises(ServiceError, match="预计归还时间必须晚于当前时间"):
        borrow(service, item_id, expected=before_now)

    assert service.list_loans()["total"] == 0
    assert service.get_item(item_id)["available_quantity"] == 1


def test_crossing_midnight_keeps_utc_comparison_and_overdue_transition(service, clock):
    item_id = create_item(service)
    result = borrow(service, item_id, expected="2026-01-02T00:30:00+00:00")
    service.approve_loan(result["id"])

    clock.value = clock.value.replace(day=2, hour=0, minute=1)
    on_time = service.list_loans(status="approved")
    assert on_time["total"] == 1
    assert on_time["items"][0]["effective_status"] == "approved"
    assert service.dashboard_stats()["overdue"] == 0

    clock.value = clock.value.replace(hour=0, minute=31)
    overdue = service.list_loans(status="overdue")
    assert overdue["total"] == 1
    assert overdue["items"][0]["effective_status"] == "overdue"
    assert service.dashboard_stats()["overdue"] == 1

    service.return_loan(result["id"])
    assert service.get_item(item_id)["available_quantity"] == 1
    assert service.list_loans(status="returned")["total"] == 1


def test_inactive_item_keeps_historical_records_and_only_blocks_new_loans(service):
    item_id = create_item(service, quantity=1)
    old_loan = borrow(service, item_id, name="历史居民")
    service.set_item_active(item_id, False)

    assert service.list_items(active_only=True) == []
    assert service.list_loans(search="历史居民")["total"] == 1
    assert service.get_loan(old_loan["id"])["item_name_snapshot"] == "测试电钻"
    with pytest.raises(ServiceError, match="已停用"):
        borrow(service, item_id, name="新居民")


def test_no_review_item_is_lent_immediately_and_time_is_saved_as_utc(service):
    item_id = create_item(service, quantity=1, review=False)
    result = borrow(
        service,
        item_id,
        expected="2026-01-02T08:00",
    )

    assert result["status"] == "approved"
    loan = service.get_loan(result["id"])
    assert loan["expected_return_at"] == "2026-01-02T00:00:00.000000+00:00"
    assert loan["borrowed_at"] == "2026-01-01T23:50:00.000000+00:00"
    assert service.get_item(item_id)["available_quantity"] == 0
    assert service.dashboard_stats()["in_borrow"] == 1


def test_search_status_and_pagination(service, clock):
    item_id = create_item(service, quantity=20)
    for index in range(13):
        result = borrow(
            service,
            item_id,
            name=f"居民{index:02d}",
            expected=f"2026-01-0{2 + index % 3}T08:00:00+00:00",
        )
        if index % 2 == 0:
            service.approve_loan(result["id"])

    first_page = service.list_loans(page=1, per_page=10)
    second_page = service.list_loans(page=2, per_page=10)
    assert first_page["total"] == 13
    assert first_page["pages"] == 2
    assert len(first_page["items"]) == 10
    assert len(second_page["items"]) == 3

    searched = service.list_loans(search="居民07")
    assert searched["total"] == 1
    assert searched["items"][0]["borrower_name"] == "居民07"

    pending = service.list_loans(status="pending")
    approved = service.list_loans(status="approved")
    assert pending["total"] == 6
    assert approved["total"] == 7

