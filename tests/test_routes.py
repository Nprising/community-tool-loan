from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app


def test_full_borrow_approve_return_and_csv_flow(tmp_path, clock):
    application = create_app(
        database_path=tmp_path / "routes.sqlite3",
        clock=clock,
        seed_examples=False,
    )

    with TestClient(application) as client:
        create_response = client.post(
            "/admin/items",
            data={
                "name": "冲击电钻",
                "quantity": "2",
                "deposit": "88.50",
                "requires_review": "1",
            },
            follow_redirects=False,
        )
        assert create_response.status_code == 303

        item = application.state.service.list_items()[0]
        borrow_response = client.post(
            "/loans",
            data={
                "item_id": str(item["id"]),
                "borrower_name": "李阿姨",
                "phone": "139 1234 5678",
                "quantity": "1",
                "expected_return_at": "2026-01-02T08:00",
            },
            follow_redirects=False,
        )
        assert borrow_response.status_code == 303
        assert "/borrow/success/" in borrow_response.headers["location"]
        loan_id = int(borrow_response.headers["location"].rsplit("/", 1)[-1])

        success_page = client.get(f"/borrow/success/{loan_id}")
        assert success_page.status_code == 200
        assert "等待审核" in success_page.text
        assert "李阿姨" in success_page.text

        approve_response = client.post(
            f"/admin/loans/{loan_id}/approve",
            data={"next": "/admin/loans"},
            follow_redirects=False,
        )
        assert approve_response.status_code == 303

        detail_page = client.get(f"/admin/loans/{loan_id}")
        assert detail_page.status_code == 200
        assert "已借出" in detail_page.text
        assert "审核通过并办理借出" in detail_page.text

        return_response = client.post(
            f"/admin/loans/{loan_id}/return",
            data={"next": "/admin/loans"},
            follow_redirects=False,
        )
        assert return_response.status_code == 303
        returned_page = client.get(f"/admin/loans/{loan_id}")
        assert "已归还" in returned_page.text

        csv_response = client.get("/admin/loans/export.csv?status=returned")
        assert csv_response.status_code == 200
        assert csv_response.content.startswith(b"\xef\xbb\xbf")
        assert "text/csv" in csv_response.headers["content-type"]
        assert "filename*=UTF-8''" in csv_response.headers["content-disposition"]
        csv_text = csv_response.content.decode("utf-8-sig")
        assert "登记编号,物品,数量" in csv_text
        assert "李阿姨" in csv_text
        assert "已归还" in csv_text

        item_after_return = application.state.service.get_item(item["id"])
        assert item_after_return["available_quantity"] == 2


def test_pages_render_and_invalid_borrow_form_returns_error(tmp_path, clock):
    application = create_app(
        database_path=tmp_path / "pages.sqlite3",
        clock=clock,
        seed_examples=False,
    )

    with TestClient(application) as client:
        service = application.state.service
        item_id = service.create_item(
            name="家用折叠梯",
            quantity=1,
            deposit_cents=5000,
            requires_review=True,
        )

        for path in ("/", f"/borrow/{item_id}", "/admin/items", "/admin/loans"):
            response = client.get(path)
            assert response.status_code == 200, path

        invalid = client.post(
            "/loans",
            data={
                "item_id": str(item_id),
                "borrower_name": "王叔叔",
                "phone": "13800000000",
                "quantity": "0",
                "expected_return_at": "2026-01-02T08:00",
            },
            follow_redirects=False,
        )
        assert invalid.status_code == 303
        error_target = invalid.headers["location"]
        assert "error=" in error_target

        error_page = client.get(error_target)
        assert "借用数量必须大于 0" in error_page.text
        assert service.list_loans()["total"] == 0


def test_inactive_item_page_is_visible_but_borrow_disabled(tmp_path, clock):
    application = create_app(
        database_path=tmp_path / "inactive.sqlite3",
        clock=clock,
        seed_examples=False,
    )

    with TestClient(application) as client:
        service = application.state.service
        item_id = service.create_item(
            name="便携投影仪",
            quantity=1,
            deposit_cents=30000,
            requires_review=True,
        )
        service.set_item_active(item_id, False)

        response = client.get(f"/borrow/{item_id}")
        assert response.status_code == 410
        assert "该物品已停用" in response.text
        assert "disabled" in response.text

        admin_items = client.get("/admin/items")
        assert admin_items.status_code == 200
        assert "已停用" in admin_items.text

