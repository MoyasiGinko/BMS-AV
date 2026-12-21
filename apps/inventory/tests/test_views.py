"""Integration tests for inventory views, HTMX partials, transfers, adjustments, and reconciliation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Product, ProductType, Unit
from apps.inventory import selectors, services
from apps.inventory.models import AdjustmentReason
from apps.tenancy.models import Branch, Membership, Organization, Role, Warehouse, WarehouseType
from apps.warehouses import services as wh_services


@pytest.fixture
def view_setup(db: None) -> dict[str, Any]:
    user = User.objects.create_user(email="inv_user@example.com", password="Password123!")
    org = Organization.objects.create(name="View Test Org", slug="view-test-org")

    role = Role.objects.create(
        organization=org,
        name="Owner",
        permissions=[
            "inventory.view",
            "inventory.create",
            "inventory.adjust",
            "inventory.transfer",
            "inventory.count",
            "inventory.manage",
        ],
    )
    Membership.objects.create(
        organization=org,
        user=user,
        role=role,
        is_owner=True,
        status=Membership.STATUS_ACTIVE,
    )

    client = Client()
    client.force_login(user)

    branch = Branch.objects.create(organization=org, name="HQ Branch", code="HQ")
    branch_annex = Branch.objects.create(organization=org, name="Annex Branch", code="ANNEX")
    wh1 = Warehouse.objects.create(
        organization=org, branch=branch, name="Main WH", code="W1", is_default=True
    )
    wh2 = Warehouse.objects.create(organization=org, branch=branch_annex, name="Annex WH", code="W2")

    unit = Unit.objects.create(organization=org, name="Piece", code="PCS")
    cat = Category.objects.create(organization=org, name="General", slug="general")
    prod = Product.objects.create(
        organization=org,
        name="Test Tool",
        sku="TOOL-01",
        category=cat,
        unit=unit,
        type=ProductType.STOCK,
    )

    services.receive_stock(
        organization=org,
        warehouse=wh1,
        product=prod,
        quantity=Decimal("20.0000"),
        unit_cost=Decimal("15.0000"),
    )

    return {
        "client": client,
        "org": org,
        "warehouse_1": wh1,
        "warehouse_2": wh2,
        "product": prod,
        "headers": {"HTTP_X_ORGANIZATION_ID": str(org.public_id)},
    }


@pytest.mark.django_db
class TestInventoryViews:
    def test_stock_level_list_view(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]

        resp = client.get(reverse("inventory:stock_level_list"), **headers)
        assert resp.status_code == 200
        assert "Test Tool" in resp.content.decode()

        # HTMX partial
        htmx_headers = {**headers, "HTTP_HX_REQUEST": "true"}
        resp_htmx = client.get(reverse("inventory:stock_level_list"), **htmx_headers)
        assert resp_htmx.status_code == 200
        assert "stock-level-table-container" in resp_htmx.content.decode()

    def test_stock_movement_list_view(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]

        resp = client.get(reverse("inventory:movement_list"), **headers)
        assert resp.status_code == 200
        assert "Receipt" in resp.content.decode()

        htmx_headers = {**headers, "HTTP_HX_REQUEST": "true"}
        resp_htmx = client.get(reverse("inventory:movement_list"), **htmx_headers)
        assert resp_htmx.status_code == 200
        assert "movement-table-container" in resp_htmx.content.decode()

    def test_adjustment_create_and_detail(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        wh: Warehouse = view_setup["warehouse_1"]
        prod: Product = view_setup["product"]

        # GET form (redirects to warehouses:adjustment_create)
        resp_get = client.get(reverse("inventory:adjustment_create"), follow=True, **headers)
        assert resp_get.status_code == 200

        # POST form
        post_data = {
            "warehouse_id": wh.pk,
            "product_id": prod.pk,
            "reason": AdjustmentReason.DAMAGE,
            "quantity": "-2.0000",
            "notes": "Damaged during handling",
        }
        resp_post = client.post(reverse("inventory:adjustment_create"), post_data, **headers)
        assert resp_post.status_code == 302

        # Follow to detail view
        resp_detail = client.get(resp_post.url, **headers)
        assert resp_detail.status_code == 200
        assert "Damaged Goods" in resp_detail.content.decode()

    def test_transfer_create_and_detail(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        wh1: Warehouse = view_setup["warehouse_1"]
        wh2: Warehouse = view_setup["warehouse_2"]
        prod: Product = view_setup["product"]

        # GET form
        resp_get = client.get(reverse("inventory:transfer_create"), **headers)
        assert resp_get.status_code == 200

        # POST form
        post_data = {
            "source_warehouse_id": wh1.pk,
            "destination_warehouse_id": wh2.pk,
            "lines-TOTAL_FORMS": "1",
            "lines-INITIAL_FORMS": "1",
            "lines-MIN_NUM_FORMS": "0",
            "lines-MAX_NUM_FORMS": "1",
            "lines-0-product_id": prod.pk,
            "lines-0-variant_id": "",
            "lines-0-quantity": "5.0000",
            "notes": "Relocation to annex",
        }
        resp_post = client.post(reverse("inventory:transfer_create"), post_data, **headers)
        assert resp_post.status_code == 302

        resp_detail = client.get(resp_post.url, **headers)
        assert resp_detail.status_code == 200
        assert "Main WH" in resp_detail.content.decode()
        assert "Annex WH" in resp_detail.content.decode()

    def test_cycle_count_flow(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        wh: Warehouse = view_setup["warehouse_1"]

        # Create cycle count
        resp_create = client.post(
            reverse("inventory:count_create"),
            {"warehouse_id": wh.pk, "scheduled_date": "2026-10-08", "notes": "Auditing"},
            **headers,
        )
        assert resp_create.status_code == 302

        detail_url = resp_create.url
        resp_get = client.get(detail_url, **headers)
        assert resp_get.status_code == 200
        assert "Inventory Count Lines" in resp_get.content.decode()

        # Submit reconciliation count
        resp_submit = client.post(detail_url, {}, **headers)
        assert resp_submit.status_code == 302

    def test_reconciliation_audit_view(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]

        resp_get = client.get(reverse("inventory:reconcile"), **headers)
        assert resp_get.status_code == 200

        # POST run audit check
        resp_post = client.post(reverse("inventory:reconcile"), {"fix": "0"}, **headers)
        assert resp_post.status_code == 200
        assert "100% In Sync" in resp_post.content.decode()

    def test_batch_views_flow(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        org: Organization = view_setup["org"]
        wh: Warehouse = view_setup["warehouse_1"]
        prod: Product = view_setup["product"]

        # Receive stock with batch
        mv = services.receive_stock(
            organization=org,
            warehouse=wh,
            product=prod,
            quantity=Decimal("15.0000"),
            unit_cost=Decimal("25.0000"),
            batch="BATCH-VIEW-01",
        )

        resp_list = client.get(reverse("inventory:batch_list"), **headers)
        assert resp_list.status_code == 200
        assert "BATCH-VIEW-01" in resp_list.content.decode()

        resp_detail = client.get(reverse("inventory:batch_detail", kwargs={"pk": mv.batch.pk}), **headers)
        assert resp_detail.status_code == 200
        assert "BATCH-VIEW-01" in resp_detail.content.decode()

    def test_serial_views_flow(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        org: Organization = view_setup["org"]
        wh: Warehouse = view_setup["warehouse_1"]
        prod: Product = view_setup["product"]

        # Receive stock with serial
        services.receive_stock(
            organization=org,
            warehouse=wh,
            product=prod,
            quantity=Decimal("1.0000"),
            unit_cost=Decimal("25.0000"),
            serial_numbers=["SN-VIEW-999"],
        )

        resp_list = client.get(reverse("inventory:serial_list"), **headers)
        assert resp_list.status_code == 200
        assert "SN-VIEW-999" in resp_list.content.decode()

        sn = selectors.list_serial_numbers(organization=org, query="SN-VIEW-999").first()
        assert sn is not None
        resp_detail = client.get(reverse("inventory:serial_detail", kwargs={"pk": sn.pk}), **headers)
        assert resp_detail.status_code == 200
        assert "SN-VIEW-999" in resp_detail.content.decode()

    def test_reorder_suggestions_view(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]

        resp_get = client.get(reverse("inventory:reorder_suggestions"), **headers)
        assert resp_get.status_code == 200
        assert "Reorder Suggestions" in resp_get.content.decode()

    def test_cycle_count_start_and_complete_views(self, view_setup: dict[str, Any]) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        org: Organization = view_setup["org"]
        wh: Warehouse = view_setup["warehouse_1"]

        cnt = services.create_stock_count(
            organization=org,
            warehouse=wh,
            scheduled_date="2026-10-10",
        )

        # POST count_start
        resp_start = client.post(reverse("inventory:count_start", kwargs={"pk": cnt.pk}), **headers)
        assert resp_start.status_code == 302
        cnt.refresh_from_db()
        assert cnt.status == "in_progress"

        # POST save_progress
        resp_prog = client.post(
            reverse("inventory:count_detail", kwargs={"pk": cnt.pk}),
            {"action": "save_progress"},
            **headers,
        )
        assert resp_prog.status_code == 302

        # POST count_complete
        resp_comp = client.post(reverse("inventory:count_complete", kwargs={"pk": cnt.pk}), **headers)
        assert resp_comp.status_code == 302
        cnt.refresh_from_db()
        assert cnt.status == "completed"

    def test_add_stock_view_dedicated_and_independent_warehouses(
        self, view_setup: dict[str, Any]
    ) -> None:
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        org: Organization = view_setup["org"]
        wh1: Warehouse = view_setup["warehouse_1"]
        branch: Branch = wh1.branch

        from apps.tenancy.models import BranchWarehouseAssignment, WarehouseType  # noqa: PLC0415
        BranchWarehouseAssignment.objects.create(
            organization=org,
            branch=branch,
            warehouse=wh1,
        )

        Warehouse.objects.create(
            organization=org,
            name="Central Regional Hub",
            code="HUB-REG",
            warehouse_type=WarehouseType.INDEPENDENT,
        )

        resp = client.get(f"{reverse('inventory:add_stock')}?branch_id={branch.pk}", **headers)
        assert resp.status_code == 200
        html = resp.content.decode()
        assert "Dedicated Warehouse:" in html
        assert "Central Regional Hub" in html

    def test_stock_level_synchronized_total_and_individual_branch_filter(self, view_setup: dict[str, Any]) -> None:
        """Test synchronized warehouse combined total by default and individual outlet filtering."""
        client: Client = view_setup["client"]
        headers: dict[str, str] = view_setup["headers"]
        org: Organization = view_setup["org"]
        prod: Product = view_setup["product"]

        # Create secondary shared warehouse
        wh_synced = wh_services.create_warehouse(
            organization=org,
            name="Airport Central Transit",
            warehouse_type=WarehouseType.SECONDARY,
            code="WH-AIR-TRN",
            is_central=False,
        )

        services.receive_stock(
            organization=org,
            warehouse=wh_synced,
            product=prod,
            quantity=Decimal("120.0000"),
            unit_cost=Decimal("15.0000"),
        )

        kiosk_t1 = Branch.all_tenants.create(organization=org, name="Terminal 1 Lounge", code="T1-L")
        kiosk_t2 = Branch.all_tenants.create(organization=org, name="Terminal 2 Express", code="T2-E")

        wh_services.add_synchronized_branch(organization=org, warehouse=wh_synced, branch=kiosk_t1)
        wh_services.add_synchronized_branch(organization=org, warehouse=wh_synced, branch=kiosk_t2)

        # 1. Default stock_level_list: Displays synchronized warehouse with combined total
        resp_all = client.get(reverse("inventory:stock_level_list"), **headers)
        assert resp_all.status_code == 200
        html_all = resp_all.content.decode()
        assert "Airport Central Transit" in html_all
        assert "Combined Total" in html_all
        assert "120" in html_all

        # 2. Filter by individual branch: ?warehouse=branch:<id>
        resp_branch = client.get(
            f"{reverse('inventory:stock_level_list')}?warehouse=branch:{kiosk_t1.pk}",
            **headers,
        )
        assert resp_branch.status_code == 200
        assert resp_branch.context["is_individual_branch"] is True
        assert resp_branch.context["selected_branch"] == kiosk_t1
        assert resp_branch.context["selected_warehouse"] == wh_synced
        html_branch = resp_branch.content.decode()
        assert "Filtered to individual outlet:" in html_branch
        assert "Terminal 1 Lounge" in html_branch
        assert "Outlet View" in html_branch
        assert "View Combined Pool Total" in html_branch

        # 3. Filter by warehouse ID directly: ?warehouse=<pk>
        resp_wh = client.get(
            f"{reverse('inventory:stock_level_list')}?warehouse={wh_synced.pk}",
            **headers,
        )
        assert resp_wh.status_code == 200
        assert resp_wh.context["is_individual_branch"] is False
        assert resp_wh.context["selected_warehouse"] == wh_synced
        html_wh = resp_wh.content.decode()
        assert "Combined Total" in html_wh
