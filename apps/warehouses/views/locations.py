"""Locations and supply route views: unified location hierarchy and M:N replenishment routing."""

from __future__ import annotations

from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, F, Q, Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from apps.core.money import format_money
from apps.inventory.models import InventoryLocation, StockLevel
from apps.tenancy import selectors as tenancy_selectors
from apps.tenancy.models import Branch, Organization, Warehouse
from apps.warehouses import selectors, services
from apps.warehouses.forms import InventoryLocationForm, StockSupplyRouteForm
from apps.warehouses.views.common import (
    ValidationError,
)
from apps.warehouses.views.common import (
    can_manage as _can_manage,
)
from apps.warehouses.views.common import (
    can_view as _can_view,
)
from apps.warehouses.views.common import (
    get_org as _get_org,
)


def _handle_location_post(request: HttpRequest, org: Organization) -> HttpResponse:
    action = request.POST.get("action", "")
    wh_id = request.POST.get("warehouse_id")

    if action == "create_storage_type":
        wh_id_val = request.POST.get("warehouse_id", "").strip()
        br_id_val = request.POST.get("branch_id", "").strip()
        target_wh = selectors.get_warehouse_by_id(organization=org, warehouse_id=wh_id_val) if wh_id_val else None
        if target_wh is None and br_id_val:
            branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=br_id_val)
            if branch:
                target_wh = branch.dedicated_warehouse or branch.effective_sales_warehouse
        if target_wh is None:
            messages.error(request, _("Please select a valid warehouse or branch with an assigned warehouse."))
            return redirect("warehouses:location_list")

        name = request.POST.get("name", "").strip()
        code = request.POST.get("code", "").strip()
        can_sell = request.POST.get("can_sell") in ("on", "true", "1")
        is_default = request.POST.get("is_default_sellable") in ("on", "true", "1")
        desc = request.POST.get("description", "").strip()
        try:
            st, _loc = services.create_warehouse_storage_type(
                organization=org,
                warehouse=target_wh,
                name=name,
                code=code,
                can_sell=can_sell,
                is_default_sellable=is_default,
                description=desc,
                actor=request.user,
            )
            messages.success(request, _("Storage '%(name)s' created.") % {"name": st.name})
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
        return redirect("warehouses:location_list")

    if action == "delete":
        loc_id = request.POST.get("location_id")
        loc = selectors.get_inventory_location(organization=org, location_id=loc_id)
        if loc:
            try:
                services.delete_inventory_location(location=loc, actor=request.user)
                messages.success(request, _("Location '%(name)s' deactivated.") % {"name": loc.name})
            except ValidationError as exc:
                messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
        return_url = request.POST.get("return_url")
        if return_url in ("detail", "storage") and wh_id:
            return redirect(f"/warehouses/{wh_id}/#storage")
        return redirect("warehouses:location_list")

    form = InventoryLocationForm(request.POST)
    if form.is_valid():
        loc_id = request.POST.get("location_id")
        parent_id = form.cleaned_data.get("parent_id")
        w_id = form.cleaned_data.get("warehouse_id") or wh_id
        br_id = form.cleaned_data.get("branch_id")

        parent = selectors.get_inventory_location(organization=org, location_id=parent_id) if parent_id else None
        warehouse = selectors.get_warehouse_by_id(organization=org, warehouse_id=w_id) if w_id else None
        branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=br_id) if br_id else None

        try:
            if loc_id:
                loc = selectors.get_inventory_location(organization=org, location_id=loc_id)
                if loc:
                    services.update_inventory_location(
                        location=loc,
                        name=form.cleaned_data["name"],
                        code=form.cleaned_data["code"],
                        location_type=form.cleaned_data["location_type"],
                        parent=parent,
                        warehouse=warehouse,
                        branch=branch,
                        is_stock_holding=form.cleaned_data["is_stock_holding"],
                        is_active=form.cleaned_data["is_active"],
                        address=form.cleaned_data["address"],
                        notes=form.cleaned_data["notes"],
                    )
                    messages.success(request, _("Location '%(name)s' updated.") % {"name": loc.name})
            else:
                new_loc = services.create_inventory_location(
                    organization=org,
                    name=form.cleaned_data["name"],
                    code=form.cleaned_data["code"],
                    location_type=form.cleaned_data["location_type"],
                    parent=parent,
                    warehouse=warehouse,
                    branch=branch,
                    is_stock_holding=form.cleaned_data["is_stock_holding"],
                    address=form.cleaned_data["address"],
                    notes=form.cleaned_data["notes"],
                    actor=request.user,
                )
                messages.success(request, _("Location '%(name)s' created.") % {"name": new_loc.name})
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
    else:
        for err_list in form.errors.values():
            for err in err_list:
                messages.error(request, err)

    return_url = request.POST.get("return_url")
    if return_url in ("detail", "storage") and wh_id:
        return redirect(f"/warehouses/{wh_id}/#storage")
    return redirect("warehouses:location_list")


def _build_facility_location_tree(
    *,
    org: Organization,
    warehouse_id: int | None = None,
    branch_id: int | None = None,
    storage_filter: str = "",
    query: str = "",
) -> list[dict[str, Any]]:
    """Build a nested hierarchical tree of facilities, storage partitions, and bins."""
    wh_qs = Warehouse.all_tenants.filter(organization=org, is_active=True).order_by("name")
    if warehouse_id:
        wh_qs = wh_qs.filter(pk=warehouse_id)
    warehouses = list(wh_qs)

    br_qs = Branch.all_tenants.filter(organization=org, is_active=True).order_by("name")
    if branch_id:
        br_qs = br_qs.filter(pk=branch_id)
    branches = list(br_qs)

    loc_qs = InventoryLocation.all_tenants.filter(
        organization=org, is_active=True
    ).select_related("custom_storage_type", "warehouse", "branch", "parent")
    if warehouse_id:
        loc_qs = loc_qs.filter(warehouse_id=warehouse_id)
    if branch_id:
        loc_qs = loc_qs.filter(branch_id=branch_id)

    all_locs = list(loc_qs)
    query_lower = query.lower() if query else ""

    loc_stock_stats: dict[int, dict[str, Any]] = {}
    for row in (
        StockLevel.all_tenants.filter(
            organization=org, location_id__isnull=False, on_hand__gt=0
        )
        .values("location_id")
        .annotate(
            item_count=Count("product_id", distinct=True),
            total_qty=Sum("on_hand"),
            stock_value=Sum(F("on_hand") * F("avg_cost")),
        )
    ):
        loc_stock_stats[row["location_id"]] = {
            "item_count": row["item_count"] or 0,
            "total_qty": row["total_qty"] or Decimal("0"),
            "stock_value": row["stock_value"] or Decimal("0"),
        }

    def _fmt_qty(val: Decimal) -> str:
        norm = val.normalize()
        return str(int(norm)) if norm == norm.to_integral_value() else f"{norm:f}".rstrip("0").rstrip(".")

    locs_by_wh: dict[int, list[InventoryLocation]] = {}
    locs_by_br: dict[int, list[InventoryLocation]] = {}
    standalone_locs: list[InventoryLocation] = []
    locs_by_parent: dict[int, list[InventoryLocation]] = {}

    for loc in all_locs:
        if loc.parent_id:
            locs_by_parent.setdefault(loc.parent_id, []).append(loc)
        if loc.warehouse_id:
            locs_by_wh.setdefault(loc.warehouse_id, []).append(loc)
        elif loc.branch_id:
            locs_by_br.setdefault(loc.branch_id, []).append(loc)
        else:
            standalone_locs.append(loc)

    def _matches_filter(loc: InventoryLocation) -> bool:
        if storage_filter == "sellable" and not loc.can_sell:
            return False
        if storage_filter == "internal_use" and loc.can_sell:
            return False
        if storage_filter and storage_filter not in ("sellable", "internal_use"):
            c_code = getattr(loc.custom_storage_type, "code", "") or ""
            if loc.storage_type != storage_filter and c_code.lower() != storage_filter.lower():
                return False
        if query_lower:
            return (
                query_lower in loc.name.lower()
                or query_lower in (loc.code or "").lower()
                or query_lower in (loc.full_path or "").lower()
            )
        return True

    def _build_node(loc: InventoryLocation) -> dict[str, Any] | None:
        children_nodes = []
        for child in sorted(locs_by_parent.get(loc.id, []), key=lambda c: c.name):
            child_dict = _build_node(child)
            if child_dict is not None:
                children_nodes.append(child_dict)

        self_matches = _matches_filter(loc)
        if not self_matches and not children_nodes and (query_lower or storage_filter):
            return None

        clean_name = loc.name
        if loc.warehouse and loc.name.startswith(f"{loc.warehouse.name} - "):
            clean_name = loc.name[len(f"{loc.warehouse.name} - "):]
        elif loc.branch and loc.name.startswith(f"{loc.branch.name} - "):
            clean_name = loc.name[len(f"{loc.branch.name} - "):]

        direct = loc_stock_stats.get(loc.id, {})
        item_count = direct.get("item_count", 0) + sum(c["item_count"] for c in children_nodes)
        total_qty = direct.get("total_qty", Decimal("0")) + sum((c["total_qty"] for c in children_nodes), Decimal("0"))
        stock_value = direct.get("stock_value", Decimal("0")) + sum((c["stock_value"] for c in children_nodes), Decimal("0"))

        return {
            "id": loc.id,
            "public_id": str(loc.public_id),
            "name": loc.name,
            "title": clean_name,
            "code": loc.code,
            "location_type": loc.location_type,
            "location_type_display": loc.get_location_type_display(),
            "full_path": loc.full_path,
            "storage_type": loc.storage_type,
            "custom_storage_type_name": (
                loc.custom_storage_type.name if loc.custom_storage_type else ""
            ),
            "can_sell": loc.can_sell,
            "is_stock_holding": loc.is_stock_holding,
            "is_active": loc.is_active,
            "notes": loc.notes,
            "address": loc.address,
            "parent_id": loc.parent_id,
            "warehouse_id": loc.warehouse_id,
            "branch_id": loc.branch_id,
            "item_count": item_count,
            "total_qty": total_qty,
            "total_qty_display": _fmt_qty(total_qty),
            "stock_value": stock_value,
            "stock_balance_display": format_money(stock_value, currency=org.currency),
            "children": children_nodes,
            "descendant_count": len(children_nodes) + sum(c["descendant_count"] for c in children_nodes),
        }

    facilities = []
    # 1. Warehouses
    for wh in warehouses:
        wh_loc_list = locs_by_wh.get(wh.id, [])
        if not wh_loc_list and (query_lower or storage_filter):
            continue
        wh_loc_ids = {l.id for l in wh_loc_list}
        root_locs = [l for l in wh_loc_list if l.parent_id is None or l.parent_id not in wh_loc_ids]
        root_nodes = []
        for r in sorted(root_locs, key=lambda r: (not r.can_sell, r.name)):
            r_dict = _build_node(r)
            if r_dict is not None:
                root_nodes.append(r_dict)

        if root_nodes or (not query_lower and not storage_filter and not warehouse_id):
            total_bins = sum(1 for l in wh_loc_list if l.is_stock_holding)
            facilities.append({
                "facility_type": "warehouse",
                "id": wh.id,
                "name": wh.name,
                "code": wh.code,
                "warehouse_type": wh.warehouse_type,
                "is_central": wh.is_central,
                "total_locations": len(wh_loc_list),
                "total_bins": total_bins,
                "nodes": root_nodes,
            })

    # 2. Outlets / Branches with direct locations
    for br in branches:
        br_loc_list = locs_by_br.get(br.id, [])
        if not br_loc_list:
            continue
        br_loc_ids = {l.id for l in br_loc_list}
        root_locs = [l for l in br_loc_list if l.parent_id is None or l.parent_id not in br_loc_ids]
        root_nodes = []
        for r in sorted(root_locs, key=lambda r: (not r.can_sell, r.name)):
            r_dict = _build_node(r)
            if r_dict is not None:
                root_nodes.append(r_dict)

        if root_nodes or (not query_lower and not storage_filter and not branch_id):
            facilities.append({
                "facility_type": "branch",
                "id": br.id,
                "name": br.name,
                "code": br.code,
                "is_headquarters": br.is_headquarters,
                "total_locations": len(br_loc_list),
                "total_bins": sum(1 for l in br_loc_list if l.is_stock_holding),
                "nodes": root_nodes,
            })

    # 3. Standalone / Unassigned
    if standalone_locs:
        st_ids = {l.id for l in standalone_locs}
        root_locs = [l for l in standalone_locs if l.parent_id is None or l.parent_id not in st_ids]
        root_nodes = []
        for r in sorted(root_locs, key=lambda r: (not r.can_sell, r.name)):
            r_dict = _build_node(r)
            if r_dict is not None:
                root_nodes.append(r_dict)
        if root_nodes:
            facilities.append({
                "facility_type": "standalone",
                "id": 0,
                "name": _("General / Unassigned Locations"),
                "code": "GEN",
                "total_locations": len(standalone_locs),
                "total_bins": sum(1 for l in standalone_locs if l.is_stock_holding),
                "nodes": root_nodes,
            })

    return facilities


@login_required
@require_http_methods(["GET", "POST"])
def location_list_view(request: HttpRequest) -> HttpResponse:
    """Unified location directory, storage hierarchy visualizer, and sub-location manager."""
    org = _get_org(request)
    if not _can_view(request.user, org):
        raise PermissionDenied(_("You do not have permission to view locations."))

    can_manage = _can_manage(request.user, org)
    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied(_("You do not have permission to manage locations."))
        return _handle_location_post(request, org)

    wh_filter = request.GET.get("warehouse")
    br_filter = request.GET.get("branch")
    storage_filter = request.GET.get("storage_type", "").strip()
    query = request.GET.get("q", "").strip()

    wh_id = int(wh_filter) if wh_filter and wh_filter.isdigit() else None
    br_id = int(br_filter) if br_filter and br_filter.isdigit() else None

    facilities_tree = _build_facility_location_tree(
        org=org,
        warehouse_id=wh_id,
        branch_id=br_id,
        storage_filter=storage_filter,
        query=query,
    )

    all_active_locs = InventoryLocation.all_tenants.filter(organization=org, is_active=True)
    total_locations = all_active_locs.count()
    sellable_locations_count = all_active_locs.filter(
        Q(custom_storage_type__can_sell=True, custom_storage_type__is_active=True)
        | Q(custom_storage_type__isnull=True, storage_type="sellable")
    ).count()
    internal_locations_count = all_active_locs.filter(
        Q(custom_storage_type__can_sell=False)
        | Q(custom_storage_type__isnull=True, storage_type="internal_use")
    ).count()
    stock_holding_count = all_active_locs.filter(is_stock_holding=True).count()

    warehouses = selectors.list_warehouses(organization=org, active_only=False)
    branches = tenancy_selectors.list_organization_branches(organization_id=org.pk)
    storage_types = selectors.list_warehouse_storage_types(organization=org, active_only=True)

    return render(
        request,
        "warehouses/location_list.html",
        {
            "organization": org,
            "facilities_tree": facilities_tree,
            "locations": all_active_locs.order_by("name"),
            "warehouses": warehouses,
            "branches": branches,
            "storage_types": storage_types,
            "total_facilities": len(facilities_tree),
            "total_locations": total_locations,
            "sellable_locations_count": sellable_locations_count,
            "internal_locations_count": internal_locations_count,
            "stock_holding_count": stock_holding_count,
            "selected_warehouse": wh_filter or "",
            "selected_branch": br_filter or "",
            "selected_storage": storage_filter,
            "search_query": query,
            "can_manage": can_manage,
            "active_subtab": "locations",
        },
    )


def _handle_route_delete(request: HttpRequest, org: Organization) -> None:
    route_id = request.POST.get("route_id")
    route = selectors.get_supply_route(organization=org, route_id=route_id)
    if route:
        services.delete_supply_route(route=route, actor=request.user)
        messages.success(request, _("Supply route removed."))


def _handle_route_toggle_active(request: HttpRequest, org: Organization) -> None:
    route_id = request.POST.get("route_id")
    route = selectors.get_supply_route(organization=org, route_id=route_id)
    if route:
        new_state = not route.is_active
        services.update_supply_route(
            route=route,
            is_active=new_state,
            actor=request.user,
        )
        msg = _("Supply route activated.") if new_state else _("Supply route paused.")
        messages.success(request, msg)


def _handle_route_edit(request: HttpRequest, org: Organization) -> None:
    route_id = request.POST.get("route_id")
    route = selectors.get_supply_route(organization=org, route_id=route_id)
    if not route:
        messages.error(request, _("Supply route not found."))
        return

    try:
        priority = int(request.POST.get("priority", 1))
        lead_time_days = int(request.POST.get("lead_time_days", 0))
        is_preferred = request.POST.get("is_preferred") in ("on", "true", "1", True)
        can_auto_replenish = request.POST.get("can_auto_replenish") in ("on", "true", "1", True)
        is_active = (
            request.POST.get("is_active") in ("on", "true", "1", True)
            if "is_active" in request.POST
            else None
        )
        notes = request.POST.get("notes", "").strip()

        services.update_supply_route(
            route=route,
            priority=priority,
            lead_time_days=lead_time_days,
            is_preferred=is_preferred,
            can_auto_replenish=can_auto_replenish,
            is_active=is_active,
            notes=notes,
            actor=request.user,
        )
        messages.success(request, _("Supply route updated."))
    except (ValueError, ValidationError) as exc:
        messages.error(request, str(exc.message if hasattr(exc, "message") else exc))


def _handle_route_create(request: HttpRequest, org: Organization) -> None:
    form = StockSupplyRouteForm(request.POST)
    if not form.is_valid():
        for err_list in form.errors.values():
            for err in err_list:
                messages.error(request, err)
        return

    src_id = form.cleaned_data["source_location_id"]
    dst_id = form.cleaned_data["destination_location_id"]
    src = selectors.get_inventory_location(organization=org, location_id=src_id)
    dst = selectors.get_inventory_location(organization=org, location_id=dst_id)

    if not src or not dst:
        messages.error(request, _("Invalid source or destination location."))
        return

    try:
        services.create_supply_route(
            organization=org,
            source_location=src,
            destination_location=dst,
            priority=form.cleaned_data["priority"],
            lead_time_days=form.cleaned_data["lead_time_days"],
            is_preferred=form.cleaned_data["is_preferred"],
            can_auto_replenish=form.cleaned_data["can_auto_replenish"],
            notes=form.cleaned_data["notes"],
            actor=request.user,
        )
        messages.success(
            request,
            _("Supply route '%(src)s -> %(dst)s' configured.")
            % {"src": src.name, "dst": dst.name},
        )
    except ValidationError as exc:
        messages.error(request, str(exc.message if hasattr(exc, "message") else exc))


def _handle_supply_route_post(request: HttpRequest, org: Organization) -> HttpResponse:
    action = request.POST.get("action", "")
    if action == "create_storage_type":
        wh_id_val = request.POST.get("warehouse_id", "").strip()
        br_id_val = request.POST.get("branch_id", "").strip()
        target_wh = selectors.get_warehouse_by_id(organization=org, warehouse_id=wh_id_val) if wh_id_val else None
        if target_wh is None and br_id_val:
            branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=br_id_val)
            if branch:
                target_wh = branch.dedicated_warehouse or branch.effective_sales_warehouse
        if target_wh is None:
            messages.error(request, _("Please select a valid warehouse or branch with an assigned warehouse."))
            return redirect("warehouses:location_list")

        name = request.POST.get("name", "").strip()
        code = request.POST.get("code", "").strip()
        can_sell = request.POST.get("can_sell") in ("on", "true", "1")
        is_default = request.POST.get("is_default_sellable") in ("on", "true", "1")
        desc = request.POST.get("description", "").strip()
        try:
            st, _loc = services.create_warehouse_storage_type(
                organization=org,
                warehouse=target_wh,
                name=name,
                code=code,
                can_sell=can_sell,
                is_default_sellable=is_default,
                description=desc,
                actor=request.user,
            )
            messages.success(request, _("Storage '%(name)s' created.") % {"name": st.name})
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
        return redirect("warehouses:location_list")

    if action == "delete":
        _handle_route_delete(request, org)
    elif action == "toggle_active":
        _handle_route_toggle_active(request, org)
    elif action == "edit":
        _handle_route_edit(request, org)
    else:
        _handle_route_create(request, org)

    return redirect("warehouses:route_list")


@login_required
@require_http_methods(["GET", "POST"])
def supply_route_list_view(request: HttpRequest) -> HttpResponse:
    """Dynamic M:N replenishment routing matrix between warehouses, hubs, and outlets."""
    org = _get_org(request)
    if not _can_view(request.user, org):
        raise PermissionDenied(_("You do not have permission to view supply routes."))

    can_manage = _can_manage(request.user, org)
    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied(_("You do not have permission to manage supply routes."))
        return _handle_supply_route_post(request, org)

    routes = selectors.list_supply_routes(organization=org, active_only=False)
    locations = selectors.list_inventory_locations(organization=org, is_stock_holding=True)

    locations_payload = [
        {
            "id": loc.pk,
            "name": loc.name,
            "type_display": loc.get_location_type_display(),
            "is_warehouse": bool(loc.warehouse_id or "warehouse" in loc.location_type.lower() or "hub" in loc.location_type.lower()),
            "is_outlet": bool(loc.branch_id or "outlet" in loc.location_type.lower() or "store" in loc.location_type.lower()),
        }
        for loc in locations
    ]

    return render(
        request,
        "warehouses/supply_route_list.html",
        {
            "organization": org,
            "routes": routes,
            "locations": locations,
            "locations_payload": locations_payload,
            "total_routes": routes.count(),
            "preferred_count": routes.filter(is_preferred=True).count(),
            "can_manage": can_manage,
            "active_subtab": "routes",
        },
    )
