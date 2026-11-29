"""Operating branch directory and detail views."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from apps.inventory import selectors as inventory_selectors
from apps.inventory.models import StockTransfer, TransferStatus
from apps.tenancy import selectors as tenancy_selectors
from apps.tenancy import services as tenancy_services
from apps.tenancy.models import (
    Branch,
    BranchWarehouse,
    BranchWarehouseAssignment,
    BranchWarehouseRelationshipType,
    Organization,
    WarehouseType,
)
from apps.warehouses import selectors, services
from apps.warehouses.forms import BranchForm
from apps.warehouses.models import Warehouse
from apps.warehouses.views.common import ValidationError, can_manage, can_view, get_org

_can_manage = can_manage
_can_view = can_view
_get_org = get_org


def _handle_branch_list_save(request: HttpRequest, org: Organization, form: BranchForm) -> None:
    if not form.is_valid():
        for err_list in form.errors.values():
            for err in err_list:
                messages.error(request, err)
        return

    branch_id = request.POST.get("branch_id")
    try:
        if branch_id:
            branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=branch_id)
            if branch:
                tenancy_services.update_branch(
                    branch=branch,
                    name=form.cleaned_data["name"],
                    code=form.cleaned_data["code"],
                    address=form.cleaned_data["address"],
                    phone=form.cleaned_data["phone"],
                    is_headquarters=form.cleaned_data["is_headquarters"],
                    is_active=form.cleaned_data["is_active"],
                    actor=request.user,
                )
                messages.success(request, _("Branch '%(name)s' updated.") % {"name": branch.name})
        else:
            new_branch = tenancy_services.create_branch(
                organization=org,
                name=form.cleaned_data["name"],
                code=form.cleaned_data["code"],
                address=form.cleaned_data["address"],
                phone=form.cleaned_data["phone"],
                is_headquarters=form.cleaned_data["is_headquarters"],
                warehouse_name=form.cleaned_data.get("warehouse_name") or None,
                warehouse_code=form.cleaned_data.get("warehouse_code") or None,
                warehouse_address=form.cleaned_data.get("warehouse_address") or None,
                actor=request.user,
            )
            messages.success(
                request,
                _("Branch '%(name)s' created with dedicated warehouse.") % {"name": new_branch.name},
            )
    except ValidationError as exc:
        messages.error(request, str(exc.message if hasattr(exc, "message") else exc))


def _handle_branch_list_post(request: HttpRequest, org: Organization) -> HttpResponse:
    action = request.POST.get("action", "")
    if action == "delete":
        branch_id = request.POST.get("branch_id")
        branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=branch_id)
        if branch:
            try:
                tenancy_services.delete_branch(branch=branch, actor=request.user)
                messages.success(request, _("Branch '%(name)s' deleted.") % {"name": branch.name})
            except ValidationError as exc:
                messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
    elif action in ("link_warehouse", "link_warehouses", "link_branch"):
        branch_id = request.POST.get("branch_id")
        branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=branch_id)
        if branch:
            _process_link_warehouse_post(request, org, branch)
    elif action in ("unlink_warehouse", "unlink_branch"):
        branch_id = request.POST.get("branch_id")
        wh_id = request.POST.get("warehouse_id")
        branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=branch_id)
        wh = selectors.get_warehouse_by_id(organization_id=org.pk, warehouse_id=wh_id)
        if branch and wh:
            services.unlink_warehouse_from_branch(
                organization=org, branch=branch, warehouse=wh, actor=request.user
            )
            messages.success(
                request,
                _("Unlinked warehouse '%(wh)s' from branch '%(br)s'.") % {"wh": wh.name, "br": branch.name},
            )
    elif action == "set_default_warehouse":
        branch_id = request.POST.get("branch_id")
        wh_id = request.POST.get("warehouse_id")
        branch = tenancy_selectors.get_branch_by_id(organization_id=org.pk, branch_id=branch_id)
        wh = selectors.get_warehouse_by_id(organization_id=org.pk, warehouse_id=wh_id)
        if branch and wh:
            services.set_branch_default_warehouse(
                organization=org, branch=branch, warehouse=wh, actor=request.user
            )
            messages.success(
                request,
                _("Warehouse '%(wh)s' set as primary fulfillment hub for %(branch)s.")
                % {"wh": wh.name, "branch": branch.name},
            )
    else:
        _handle_branch_list_save(request, org, BranchForm(request.POST))

    return redirect("warehouses:branch_list")


@login_required
@require_http_methods(["GET", "POST"])
def branch_list_view(request: HttpRequest) -> HttpResponse:
    """Operating branches directory and management."""
    org = _get_org(request)
    if not _can_view(request.user, org):
        raise PermissionDenied(_("You do not have permission to view branches."))

    can_manage = _can_manage(request.user, org)
    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied(_("You do not have permission to manage branches."))
        return _handle_branch_list_post(request, org)

    branches = tenancy_selectors.list_organization_branches(organization_id=org.pk).select_related(
        "dedicated_assignment__warehouse"
    )
    warehouses = selectors.list_warehouses(organization_id=org.pk, active_only=False).prefetch_related(
        "storage_types"
    )
    mappings = selectors.list_branch_warehouse_mappings(organization_id=org.pk).prefetch_related(
        "storage_sync_links__storage_type"
    )
    transfer_permissions = selectors.list_warehouse_transfer_permissions(organization_id=org.pk)

    total_branches = branches.count()
    hq_branch = branches.filter(is_headquarters=True).first()
    active_branches = branches.filter(is_active=True).count()

    return render(
        request,
        "warehouses/branch_list.html",
        {
            "organization": org,
            "branches": branches,
            "warehouses": warehouses,
            "mappings": mappings,
            "transfer_permissions": transfer_permissions,
            "total_branches": total_branches,
            "hq_branch": hq_branch,
            "active_branches": active_branches,
            "can_manage": can_manage,
            "active_subtab": "branches",
        },
    )


def _process_link_warehouse_post(request: HttpRequest, org: Organization, branch: Branch) -> None:
    wh_ids = [int(x) for x in request.POST.getlist("warehouse_ids") if str(x).isdigit()]
    single_wh = request.POST.get("warehouse_id")
    if single_wh and str(single_wh).isdigit() and int(single_wh) not in wh_ids:
        wh_ids.append(int(single_wh))
    if not wh_ids:
        messages.error(request, _("Warehouse not found."))
        return

    primary_wh_raw = request.POST.get("primary_warehouse_id")
    primary_wh_id = int(primary_wh_raw) if primary_wh_raw and str(primary_wh_raw).isdigit() else None
    if not primary_wh_id and request.POST.get("is_default") in ("on", "true", "True", "1") and wh_ids:
        primary_wh_id = wh_ids[0]

    is_synced = request.POST.get("is_storage_synced") in ("on", "true", "True", "1")
    can_sell = request.POST.get("can_sell", "true") in ("on", "true", "True", "1")
    can_replenish = request.POST.get("can_replenish", "true") in ("on", "true", "True", "1")
    pri = request.POST.get("priority", "1")
    priority_val = int(pri) if str(pri).isdigit() else 1

    for wh_id in wh_ids:
        wh = selectors.get_warehouse_by_id(organization_id=org.pk, warehouse_id=wh_id)
        if not wh:
            continue
        is_default = (wh.pk == primary_wh_id)
        try:
            services.link_warehouse_to_branch(
                organization=org,
                branch=branch,
                warehouse=wh,
                is_default=is_default,
                can_sell=can_sell,
                can_replenish=can_replenish,
                is_storage_synced=is_synced,
                priority=priority_val,
                actor=request.user,
            )
            messages.success(request, _("Connected warehouse '%(wh)s' to branch '%(br)s'.") % {"wh": wh.name, "br": branch.name})
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))


def _handle_branch_config_update(
    request: HttpRequest,
    org: Organization,
    branch: Branch,
) -> HttpResponse:
    name = request.POST.get("name", "").strip()
    code = request.POST.get("code", "").strip()
    phone = request.POST.get("phone", "").strip()
    address = request.POST.get("address", "").strip()
    is_hq = request.POST.get("is_headquarters") in ("on", "true", "True", "1")
    is_active = request.POST.get("is_active") in ("on", "true", "True", "1")
    requires_auth = request.POST.get("requires_transfer_authorization") in ("on", "true", "True", "1")

    if not name:
        messages.error(request, _("Branch name is required."))
        return redirect("warehouses:branch_detail", branch_id=branch.pk)

    try:
        tenancy_services.update_branch(
            branch=branch,
            name=name,
            code=code,
            address=address,
            phone=phone,
            is_headquarters=is_hq,
            is_active=is_active,
            actor=request.user,
        )
        services.set_branch_transfer_authorization_requirement(
            organization=org,
            branch=branch,
            requires_authorization=requires_auth,
            actor=request.user,
        )
        messages.success(request, _("Branch configurations saved."))
    except ValidationError as exc:
        messages.error(request, str(exc.message if hasattr(exc, "message") else exc))

    return redirect(f"/warehouses/branches/{branch.pk}/#configs")


def _handle_branch_dedicated_assignment(
    request: HttpRequest,
    org: Organization,
    branch: Branch,
    action: str,
) -> HttpResponse:
    if action == "assign_dedicated_warehouse":
        wh_id = request.POST.get("warehouse_id")
        wh = selectors.get_warehouse_by_id(organization_id=org.pk, warehouse_id=wh_id)
        if not wh:
            messages.error(request, _("Please select a warehouse to assign."))
            return redirect(f"/warehouses/branches/{branch.pk}/#warehouses")
        try:
            old_dedicated = branch.dedicated_warehouse
            if old_dedicated and old_dedicated.pk != wh.pk:
                services.assign_operational_branch(
                    organization=org,
                    warehouse=old_dedicated,
                    branch=None,
                    actor=request.user,
                )
            services.assign_operational_branch(
                organization=org,
                warehouse=wh,
                branch=branch,
                actor=request.user,
            )
            messages.success(
                request,
                _("Warehouse '%(wh)s' assigned as dedicated facility for %(branch)s.")
                % {"wh": wh.name, "branch": branch.name},
            )
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
    elif action == "detach_dedicated_warehouse":
        dedicated_wh = branch.dedicated_warehouse
        if dedicated_wh:
            try:
                services.assign_operational_branch(
                    organization=org,
                    warehouse=dedicated_wh,
                    branch=None,
                    actor=request.user,
                )
                messages.success(
                    request,
                    _("Dedicated warehouse detached from %(branch)s.") % {"branch": branch.name},
                )
            except ValidationError as exc:
                messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
        else:
            BranchWarehouseAssignment.all_tenants.filter(organization=org, branch=branch).delete()
            messages.success(
                request,
                _("Dedicated warehouse detached from %(branch)s.") % {"branch": branch.name},
            )

    return redirect(f"/warehouses/branches/{branch.pk}/#warehouses")


def _handle_branch_sync_link(
    request: HttpRequest,
    org: Organization,
    branch: Branch,
    action: str,
) -> None:
    wh_id = request.POST.get("warehouse_id")
    wh = selectors.get_warehouse_by_id(organization_id=org.pk, warehouse_id=wh_id)

    if action == "sync_warehouse":
        if not wh:
            messages.error(request, _("Please select a warehouse to sync."))
            return
        try:
            services.add_synchronized_branch(
                organization=org, warehouse=wh, branch=branch, actor=request.user
            )
            messages.success(
                request,
                _("Warehouse '%(wh)s' synchronized with branch.") % {"wh": wh.name},
            )
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))

    elif action == "remove_synced_warehouse" and wh:
        try:
            services.remove_branch_relationship(
                organization=org,
                warehouse=wh,
                branch=branch,
                relationship_type=BranchWarehouseRelationshipType.SYNCHRONIZED,
                actor=request.user,
            )
            messages.success(
                request,
                _("Removed synchronization with warehouse '%(wh)s'.") % {"wh": wh.name},
            )
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))


def _handle_branch_supply_link(
    request: HttpRequest,
    org: Organization,
    branch: Branch,
    action: str,
) -> None:
    wh_id = request.POST.get("warehouse_id")
    wh = selectors.get_warehouse_by_id(organization_id=org.pk, warehouse_id=wh_id)

    if action == "link_warehouse":
        if not wh:
            messages.error(request, _("Please select a warehouse to link."))
            return
        try:
            services.add_linked_branch(
                organization=org, warehouse=wh, branch=branch, actor=request.user
            )
            messages.success(
                request,
                _("Warehouse '%(wh)s' linked to branch for stock supply.") % {"wh": wh.name},
            )
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))

    elif action in ("remove_linked_warehouse", "unlink_warehouse") and wh:
        try:
            services.remove_branch_relationship(
                organization=org,
                warehouse=wh,
                branch=branch,
                relationship_type=BranchWarehouseRelationshipType.LINKED_SUPPLY,
                actor=request.user,
            )
            messages.success(
                request,
                _("Unlinked warehouse '%(wh)s' from branch.") % {"wh": wh.name},
            )
        except ValidationError as exc:
            messages.error(request, str(exc.message if hasattr(exc, "message") else exc))


def _handle_branch_warehouse_links(
    request: HttpRequest,
    org: Organization,
    branch: Branch,
    action: str,
) -> HttpResponse:
    if action in ("sync_warehouse", "remove_synced_warehouse"):
        _handle_branch_sync_link(request, org, branch, action)
    elif action in ("link_warehouse", "remove_linked_warehouse", "unlink_warehouse"):
        _handle_branch_supply_link(request, org, branch, action)

    return redirect(f"/warehouses/branches/{branch.pk}/#warehouses")


def _handle_branch_delete_action(
    request: HttpRequest,
    branch: Branch,
) -> HttpResponse:
    try:
        tenancy_services.delete_branch(branch=branch, actor=request.user)
        messages.success(request, _("Branch '%(name)s' deleted.") % {"name": branch.name})
        return redirect("warehouses:branch_list")
    except ValidationError as exc:
        messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
        return redirect(f"/warehouses/branches/{branch.pk}/#configs")


def _handle_branch_detail_post(
    request: HttpRequest,
    org: Organization,
    branch: Branch,
) -> HttpResponse:
    action = request.POST.get("action", "")

    if action == "update_branch":
        return _handle_branch_config_update(request, org, branch)
    if action in ("assign_dedicated_warehouse", "detach_dedicated_warehouse"):
        return _handle_branch_dedicated_assignment(request, org, branch, action)
    if action in (
        "link_warehouse",
        "unlink_warehouse",
        "sync_warehouse",
        "remove_synced_warehouse",
        "remove_linked_warehouse",
        "set_default_warehouse",
    ):
        return _handle_branch_warehouse_links(request, org, branch, action)
    if action == "delete_branch":
        return _handle_branch_delete_action(request, branch)

    return redirect("warehouses:branch_detail", branch_id=branch.pk)


@login_required
@require_http_methods(["GET", "POST"])
def branch_detail_view(request: HttpRequest, branch_id: int) -> HttpResponse:
    """Detailed management view for a single branch outlet."""
    org = _get_org(request)
    if not _can_view(request.user, org):
        raise PermissionDenied(_("You do not have permission to view branches."))

    can_manage = _can_manage(request.user, org)
    branch = get_object_or_404(Branch.all_tenants, organization=org, pk=branch_id)

    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied(_("You do not have permission to manage branches."))
        return _handle_branch_detail_post(request, org, branch)

    dedicated_wh = branch.dedicated_warehouse
    effective_wh = branch.effective_sales_warehouse
    co_located_ids = set(branch.co_located_warehouses.values_list("pk", flat=True))
    own_wh_ids = set()
    if dedicated_wh:
        own_wh_ids.add(dedicated_wh.pk)
    own_wh_ids.update(co_located_ids)
    own_wh_ids.update(Warehouse.all_tenants.filter(organization=org, branch=branch).values_list("pk", flat=True))

    synced_warehouses = (
        BranchWarehouse.all_tenants.filter(
            organization=org,
            branch=branch,
            relationship_type=BranchWarehouseRelationshipType.SYNCHRONIZED,
        )
        .exclude(warehouse_id__in=own_wh_ids)
        .select_related("warehouse")
        .order_by("warehouse__name")
    )
    synced_warehouse = synced_warehouses.first().warehouse if synced_warehouses.exists() else None

    linked_warehouses = (
        BranchWarehouse.all_tenants.filter(
            organization=org,
            branch=branch,
            relationship_type=BranchWarehouseRelationshipType.LINKED_SUPPLY,
        )
        .exclude(warehouse_id__in=own_wh_ids)
        .select_related("warehouse")
        .order_by("warehouse__name")
    )

    all_active_warehouses = list(
        Warehouse.all_tenants.filter(organization=org, is_active=True).order_by("name")
    )
    synced_wh_ids = set(synced_warehouses.values_list("warehouse_id", flat=True))
    linked_wh_ids = set(linked_warehouses.values_list("warehouse_id", flat=True))

    # Warehouses without operational branch, not synced or linked
    wh_with_branch_fk = Warehouse.all_tenants.filter(
        organization=org, branch__isnull=False
    ).values_list("pk", flat=True)
    wh_with_dedicated_assignment = BranchWarehouseAssignment.all_tenants.filter(
        organization=org, is_active=True, branch__isnull=False
    ).values_list("warehouse_id", flat=True)
    wh_with_operational_branch = set(wh_with_branch_fk) | set(wh_with_dedicated_assignment)

    available_to_dedicate = [
        wh
        for wh in all_active_warehouses
        if wh.pk not in (wh_with_operational_branch | synced_wh_ids | linked_wh_ids)
        and wh.can_have_dedicated_branch
        and not wh.is_central
        and wh.warehouse_type not in (WarehouseType.PRIMARY, WarehouseType.INDEPENDENT)
    ]
    sync_eligible_warehouses = all_active_warehouses
    link_eligible_warehouses = all_active_warehouses

    top_stock_items = []
    if effective_wh:
        top_stock_items = inventory_selectors.list_stock_levels(
            organization=org, warehouse=effective_wh
        ).order_by("-on_hand")[:5]

    recent_transfers = (
        StockTransfer.all_tenants.filter(
            Q(destination_branch=branch)
            | (Q(destination_warehouse=effective_wh) if effective_wh else Q(pk__isnull=True))
        )
        .select_related("source_warehouse", "created_by")
        .order_by("-created_at")[:8]
    )

    pending_requests = (
        StockTransfer.all_tenants.filter(
            destination_branch=branch,
            status=TransferStatus.PENDING_APPROVAL,
        )
        .select_related("source_warehouse", "created_by")
        .order_by("-created_at")
    )

    initial_tab = request.GET.get("tab", "overview").lower().strip()
    if initial_tab not in {"overview", "warehouses", "configs", "settings"}:
        initial_tab = "overview"
    if initial_tab == "settings":
        initial_tab = "configs"

    return render(
        request,
        "warehouses/branch_detail.html",
        {
            "organization": org,
            "branch": branch,
            "dedicated_warehouse": dedicated_wh,
            "effective_warehouse": effective_wh,
            "synced_warehouse": synced_warehouse,
            "synced_warehouses": synced_warehouses,
            "linked_warehouses": linked_warehouses,
            "all_warehouses": all_active_warehouses,
            "sync_eligible_warehouses": sync_eligible_warehouses,
            "link_eligible_warehouses": link_eligible_warehouses,
            "own_wh_ids": own_wh_ids,
            "synced_wh_ids": synced_wh_ids,
            "linked_wh_ids": linked_wh_ids,
            "available_to_dedicate": available_to_dedicate,
            "top_stock_items": top_stock_items,
            "recent_transfers": recent_transfers,
            "pending_requests": pending_requests,
            "initial_tab": initial_tab,
            "can_manage": can_manage,
            "active_subtab": "branches",
        },
    )
