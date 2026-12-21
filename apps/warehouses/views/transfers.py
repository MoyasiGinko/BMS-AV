"""Stock transfers views: inter-warehouse shipments, transfers tracking, and dispatch/receive."""

from __future__ import annotations

import contextlib
from decimal import Decimal, InvalidOperation
from typing import Any

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.forms import formset_factory
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from apps.catalog.models import Product, ProductType, ProductVariant
from apps.core.permissions import check_object_scope, scope_queryset
from apps.inventory import selectors as inventory_selectors
from apps.inventory.models import InventoryLocation, StockMovement, StockTransfer, StorageType, TransferStatus
from apps.tenancy.models import Warehouse
from apps.warehouses import selectors, services
from apps.warehouses.forms import (
    TransferDispatchForm,
    TransferReceiveForm,
    TransferRejectForm,
    WarehouseStockTransferForm,
    WarehouseStockTransferLineForm,
)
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


@login_required
@require_http_methods(["GET"])
def transfer_list_view(request: HttpRequest) -> HttpResponse:
    """List inter-warehouse stock transfer documents."""
    org = _get_org(request)
    if not _can_view(request.user, org):
        raise PermissionDenied(_("You do not have permission to view transfers."))

    transfers = selectors.list_stock_transfers(organization=org)
    transfers = scope_queryset(transfers, request.user, organization=org)

    src_filter = request.GET.get("source_warehouse")
    dst_filter = request.GET.get("destination_warehouse")
    status_filter = request.GET.get("status")

    if src_filter and src_filter.isdigit():
        transfers = transfers.filter(source_warehouse_id=int(src_filter))
    if dst_filter and dst_filter.isdigit():
        transfers = transfers.filter(destination_warehouse_id=int(dst_filter))
    if status_filter:
        transfers = transfers.filter(status=status_filter)

    paginator = Paginator(transfers, 20)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    warehouses = selectors.list_warehouses(organization=org, active_only=True)

    return render(
        request,
        "warehouses/transfer_list.html",
        {
            "organization": org,
            "page_obj": page_obj,
            "warehouses": warehouses,
            "selected_source": src_filter,
            "selected_destination": dst_filter,
            "selected_status": status_filter,
            "can_manage": _can_manage(request.user, org),
            "active_subtab": "transfers",
        },
    )


def _transfer_product_items(organization: Any) -> list[dict[str, Any]]:
    variants = ProductVariant.objects.filter(
        organization=organization,
        is_active=True,
    ).order_by("name")
    products = (
        Product.objects.filter(
            organization=organization,
            is_active=True,
            type=ProductType.STOCK,
        )
        .select_related("unit", "category")
        .prefetch_related(Prefetch("variants", queryset=variants))
        .order_by("name")
    )
    items = []
    for product in products:
        items.append({"product": product, "variant": None})
        items.extend({"product": product, "variant": variant} for variant in product.variants.all())
    return items


def _transfer_stock_by_warehouse(
    *, organization: Any, warehouse: Warehouse | None
) -> dict[str, dict[str, str]]:
    if warehouse is None:
        return {}
    return {
        f"{level.product_id}:{level.variant_id or 0}": {
            "on_hand": str(level.on_hand),
            "available": str(level.available),
            "on_hand_display": _format_stock_quantity(level.on_hand),
            "available_display": _format_stock_quantity(level.available),
        }
        for level in inventory_selectors.list_stock_levels(organization=organization, warehouse=warehouse)
    }


def _format_stock_quantity(quantity: Decimal) -> str:
    if quantity == 0:
        return "0"
    formatted = format(quantity, "f")
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    return "0" if formatted == "-0" else formatted


def _transfer_stock_data_response(request: HttpRequest, organization: Any) -> JsonResponse:
    warehouses = {
        str(warehouse.pk): warehouse
        for warehouse in selectors.list_warehouses(
            organization=organization,
            active_only=True,
        )
    }
    selected: dict[str, Warehouse | None] = {}
    for field_name in ("source_warehouse_id", "destination_warehouse_id"):
        raw_id = request.GET.get(field_name, "").strip()
        if raw_id and (not raw_id.isdigit() or raw_id not in warehouses):
            return JsonResponse({"error": str(_("The selected warehouse is unavailable."))}, status=404)
        selected[field_name] = warehouses.get(raw_id)

    return JsonResponse(
        {
            "source": _transfer_stock_by_warehouse(
                organization=organization,
                warehouse=selected["source_warehouse_id"],
            ),
            "destination": _transfer_stock_by_warehouse(
                organization=organization,
                warehouse=selected["destination_warehouse_id"],
            ),
        }
    )


def _transfer_line_formset(items: list[dict[str, Any]], data: Any = None) -> Any:
    initial = [
        {
            "product_id": item["product"].pk,
            "variant_id": item["variant"].pk if item["variant"] else "",
        }
        for item in items
    ]
    formset_class = formset_factory(
        WarehouseStockTransferLineForm,
        extra=0,
        max_num=max(1, len(initial)),
        validate_max=True,
    )
    return formset_class(data=data, initial=initial, prefix="lines")


def _collect_transfer_lines(
    line_formset: Any,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    item_by_key = {
        (item["product"].pk, item["variant"].pk if item["variant"] else None): item for item in items
    }
    lines_data = []
    selected_keys: set[tuple[int, int | None]] = set()

    for line_form in line_formset.forms:
        cleaned = line_form.cleaned_data
        quantity = cleaned.get("quantity")
        if quantity is None:
            continue

        product_id = cleaned.get("product_id")
        variant_id = cleaned.get("variant_id") or None
        key = (product_id, variant_id)
        item = item_by_key.get(key)
        if item is None:
            line_form.add_error(None, _("Select an active stock product and its matching variant."))
            continue
        if key in selected_keys:
            line_form.add_error(None, _("A product variant can only appear once."))
            continue

        if quantity <= 0:
            line_form.add_error("quantity", _("Enter a quantity greater than zero."))
            continue

        precision = min(item["product"].unit.precision, 4)
        quantity_step = Decimal(1).scaleb(-precision)
        if quantity.quantize(quantity_step) != quantity:
            if precision == 0:
                error = _("Enter a whole number.")
            else:
                error = _("Use up to %(precision)s decimal places.") % {"precision": precision}
            line_form.add_error("quantity", error)
            continue

        selected_keys.add(key)
        lines_data.append(
            {
                "product": item["product"],
                "variant": item["variant"],
                "quantity": quantity,
            }
        )
    return lines_data


def _validate_transfer_allowed(
    request: HttpRequest,
    org: Any,
    *,
    src_wh: Warehouse,
    dest_wh: Warehouse,
    src_loc: Any,
    dest_loc: Any,
) -> bool:
    if src_wh.pk == dest_wh.pk and src_loc.pk == dest_loc.pk:
        messages.error(request, _("Source and destination storage location cannot be the same."))
        return False

    if src_wh.pk != dest_wh.pk and not services.is_transfer_authorized(
        organization=org, source_warehouse=src_wh, destination_warehouse=dest_wh
    ):
        messages.error(
            request,
            _("Stock transfer from '%(src)s' to '%(dest)s' requires configured transfer authorization.")
            % {"src": src_wh.name, "dest": dest_wh.name},
        )
        return False
    return True


def _handle_transfer_create_post(
    request: HttpRequest,
    org: Any,
    form: WarehouseStockTransferForm,
    lines_data: list[dict[str, Any]],
) -> HttpResponse | None:
    src_wh = get_object_or_404(Warehouse.objects, organization=org, pk=form.cleaned_data["source_warehouse_id"])
    dest_wh = get_object_or_404(
        Warehouse.objects,
        organization=org,
        pk=form.cleaned_data["destination_warehouse_id"],
    )
    # Dynamically resolve source storage location
    src_st_code = form.cleaned_data.get("source_storage_type", "").strip()
    src_loc = None
    if src_st_code.isdigit():
        src_loc = InventoryLocation.objects.filter(
            organization=org,
            warehouse=src_wh,
            pk=int(src_st_code),
        ).first()
    if not src_loc and src_st_code:
        src_loc = (
            InventoryLocation.objects.filter(
                organization=org, warehouse=src_wh, custom_storage_type__code__iexact=src_st_code, is_active=True
            ).first()
            or InventoryLocation.objects.filter(
                organization=org, warehouse=src_wh, storage_type__iexact=src_st_code, is_active=True
            ).first()
        )
    if not src_loc:
        src_loc = (
            src_wh.get_internal_location()
            if src_st_code == StorageType.INTERNAL_USE
            else src_wh.get_sellable_location()
        )

    # Dynamically resolve destination storage location
    dest_st_code = form.cleaned_data.get("destination_storage_type", "").strip()
    dest_loc = None
    if dest_st_code.isdigit():
        dest_loc = InventoryLocation.objects.filter(
            organization=org,
            warehouse=dest_wh,
            pk=int(dest_st_code),
        ).first()
    if not dest_loc and dest_st_code:
        dest_loc = (
            InventoryLocation.objects.filter(
                organization=org, warehouse=dest_wh, custom_storage_type__code__iexact=dest_st_code, is_active=True
            ).first()
            or InventoryLocation.objects.filter(
                organization=org, warehouse=dest_wh, storage_type__iexact=dest_st_code, is_active=True
            ).first()
        )
    if not dest_loc:
        dest_loc = (
            dest_wh.get_internal_location()
            if dest_st_code == StorageType.INTERNAL_USE
            else dest_wh.get_sellable_location()
        )

    if not _validate_transfer_allowed(
        request, org, src_wh=src_wh, dest_wh=dest_wh, src_loc=src_loc, dest_loc=dest_loc
    ):
        return None

    notes = form.cleaned_data.get("notes", "")
    mode = form.cleaned_data.get("mode", "request")

    try:
        if mode == "direct":
            trf = services.transfer_stock(
                organization=org,
                source_warehouse=src_wh,
                destination_warehouse=dest_wh,
                lines=lines_data,
                notes=notes,
                actor=request.user,
            )
            messages.success(
                request,
                _("Stock transfer %(num)s completed directly with ledger records posted.")
                % {"num": trf.transfer_number},
            )
        else:
            trf = services.create_stock_transfer(
                organization=org,
                source_warehouse=src_wh,
                destination_warehouse=dest_wh,
                source_location=src_loc,
                destination_location=dest_loc,
                lines=lines_data,
                status=TransferStatus.PENDING_APPROVAL,
                notes=notes,
                actor=request.user,
            )
            messages.success(
                request,
                _("Stock transfer request %(num)s submitted for approval.")
                % {"num": trf.transfer_number},
            )
        return redirect("warehouses:transfer_detail", pk=trf.pk)
    except ValidationError as exc:
        messages.error(request, str(exc.message if hasattr(exc, "message") else exc))
    except Exception as err:
        messages.error(request, str(err))
    return None


def _process_transfer_create_post(
    request: HttpRequest,
    organization: Any,
    products: list[dict[str, Any]],
) -> tuple[WarehouseStockTransferForm, Any, HttpResponse | None]:
    form = WarehouseStockTransferForm(request.POST, organization=organization)
    line_formset = _transfer_line_formset(products, request.POST)
    form_valid = form.is_valid()
    line_formset_valid = line_formset.is_valid()

    if form_valid and line_formset_valid:
        lines_data = _collect_transfer_lines(line_formset, products)
        if any(line_form.errors for line_form in line_formset.forms):
            line_formset_valid = False
        if not lines_data:
            form.add_error(None, _("Enter a positive quantity for at least one product."))
            form_valid = False
        if form_valid and line_formset_valid:
            response = _handle_transfer_create_post(request, organization, form, lines_data)
            return form, line_formset, response
    return form, line_formset, None


def _transfer_create_get_form(request: HttpRequest, organization: Any) -> WarehouseStockTransferForm:
    initial = {}
    dest_branch_id = request.GET.get("destination_branch")
    if dest_branch_id and dest_branch_id.isdigit():
        from apps.warehouses.selectors import get_default_warehouse_for_branch  # noqa: PLC0415

        warehouse = get_default_warehouse_for_branch(
            organization=organization,
            branch_id=int(dest_branch_id),
        )
        if warehouse:
            initial["destination_warehouse_id"] = warehouse.pk
        else:
            warehouse = Warehouse.objects.filter(
                organization=organization,
                branch_id=dest_branch_id,
                is_active=True,
            ).first()
            if warehouse:
                initial["destination_warehouse_id"] = warehouse.pk

    if request.GET.get("destination_warehouse"):
        initial["destination_warehouse_id"] = request.GET["destination_warehouse"]
    if request.GET.get("source_warehouse"):
        initial["source_warehouse_id"] = request.GET["source_warehouse"]
    return WarehouseStockTransferForm(organization=organization, initial=initial)


def _selected_warehouse(
    warehouse_id: Any,
    available_warehouses: dict[int, Warehouse],
) -> Warehouse | None:
    raw_id = str(warehouse_id)
    if not raw_id.isdigit():
        return None
    return available_warehouses.get(int(raw_id))


@login_required
@require_http_methods(["GET", "POST"])
def transfer_create_view(request: HttpRequest) -> HttpResponse:
    """Create a stock transfer request or execute direct transfer between storage zones."""
    org = _get_org(request)
    if not _can_manage(request.user, org):
        raise PermissionDenied(_("You do not have permission to transfer stock."))
    if request.method == "GET" and request.GET.get("stock_data") == "1":
        return _transfer_stock_data_response(request, org)

    products = _transfer_product_items(org)
    if request.method == "POST":
        form, line_formset, redirect_response = _process_transfer_create_post(request, org, products)
        if redirect_response:
            return redirect_response
    else:
        form = _transfer_create_get_form(request, org)
        line_formset = _transfer_line_formset(products)

    available_warehouses = {
        warehouse.pk: warehouse for warehouse in selectors.list_warehouses(organization=org, active_only=True)
    }
    source_warehouse = _selected_warehouse(form["source_warehouse_id"].value(), available_warehouses)
    destination_warehouse = _selected_warehouse(
        form["destination_warehouse_id"].value(),
        available_warehouses,
    )
    source_stock = _transfer_stock_by_warehouse(organization=org, warehouse=source_warehouse)
    destination_stock = _transfer_stock_by_warehouse(organization=org, warehouse=destination_warehouse)
    line_rows = []
    for item, line_form in zip(products, line_formset.forms, strict=False):
        key = f"{item['product'].pk}:{item['variant'].pk if item['variant'] else 0}"
        precision = min(item["product"].unit.precision, 4)
        precision_error = (
            _("Enter a whole number.")
            if precision == 0
            else _("Use up to %(precision)s decimal places.") % {"precision": precision}
        )
        line_rows.append(
            {
                **item,
                "key": key,
                "form": line_form,
                "quantity_precision": precision,
                "precision_error": precision_error,
                "source_stock": source_stock.get(
                    key,
                    {
                        "on_hand": "0.0000",
                        "available": "0.0000",
                        "on_hand_display": "0",
                        "available_display": "0",
                    },
                ),
                "destination_stock": destination_stock.get(
                    key,
                    {
                        "on_hand": "0.0000",
                        "available": "0.0000",
                        "on_hand_display": "0",
                        "available_display": "0",
                    },
                ),
            }
        )
    storage_types = selectors.list_warehouse_storage_types(organization=org, active_only=True)

    return render(
        request,
        "warehouses/transfer_form.html",
        {
            "organization": org,
            "form": form,
            "line_formset": line_formset,
            "line_rows": line_rows,
            "storage_types": storage_types,
            "active_subtab": "transfers",
        },
    )


@login_required
@require_http_methods(["GET"])
def transfer_detail_view(request: HttpRequest, pk: int | None = None, public_id: Any = None) -> HttpResponse:
    """Detail view for a stock transfer with dual-end validation stepper and immutable movement ledger."""
    org = _get_org(request)
    if not _can_view(request.user, org):
        raise PermissionDenied(_("You do not have permission to view transfers."))

    if pk:
        trf = selectors.get_stock_transfer(organization=org, transfer_id=pk)
    else:
        trf = StockTransfer.all_tenants.filter(organization=org, public_id=public_id).select_related(
            "source_warehouse", "destination_warehouse", "source_location", "destination_location"
        ).first()

    if not trf:
        messages.error(request, _("Transfer not found."))
        return redirect("warehouses:transfer_list")

    if not check_object_scope(request.user, trf, organization=org):
        raise PermissionDenied(
            _("You do not have permission to view transfers outside your assigned branches.")
        )

    lines = trf.lines.select_related("product", "variant").all()

    # Immutable movement ledger records tied to this transfer
    movements = StockMovement.all_tenants.filter(
        organization=org,
        reference_type="inventory.StockTransfer",
        reference_id=str(trf.pk),
    ).select_related("product", "variant", "warehouse", "location", "created_by").order_by("occurred_at")

    can_manage = _can_manage(request.user, org)

    return render(
        request,
        "warehouses/transfer_detail.html",
        {
            "organization": org,
            "transfer": trf,
            "lines": lines,
            "movements": movements,
            "can_manage": can_manage,
            "dispatch_form": TransferDispatchForm(),
            "receive_form": TransferReceiveForm(),
            "reject_form": TransferRejectForm(),
            "active_subtab": "transfers",
        },
    )


@login_required
@require_http_methods(["POST"])
def transfer_approve_view(request: HttpRequest, pk: int) -> HttpResponse:
    """Approve a pending stock transfer request with optional line-level quantities."""
    org = _get_org(request)
    if not _can_manage(request.user, org):
        raise PermissionDenied(_("You do not have permission to approve transfers."))

    trf = get_object_or_404(StockTransfer.all_tenants, organization=org, pk=pk)

    line_approvals: list[dict[str, Any]] = []
    for line in trf.lines.all():
        approved_key = f"line_{line.id}_approved"
        if approved_key in request.POST:
            val = request.POST.get(approved_key, "").strip()
            if val:
                line_approvals.append({"line_id": line.id, "quantity_approved": val})

    try:
        updated = services.approve_stock_transfer(
            organization=org,
            transfer=trf,
            line_approvals=line_approvals or None,
            actor=request.user,
        )
        if updated.status == TransferStatus.PARTIALLY_APPROVED:
            messages.info(
                request,
                _("Transfer %(num)s partially approved. Ready for dispatch.") % {"num": trf.transfer_number},
            )
        else:
            messages.success(
                request,
                _("Transfer %(num)s approved. Ready for dispatch.") % {"num": trf.transfer_number},
            )
    except Exception as exc:
        messages.error(request, str(exc))

    return redirect("warehouses:transfer_detail", pk=pk)


@login_required
@require_http_methods(["POST"])
def transfer_reject_view(request: HttpRequest, pk: int) -> HttpResponse:
    """Reject a pending stock transfer request with recorded reason."""
    org = _get_org(request)
    if not _can_manage(request.user, org):
        raise PermissionDenied(_("You do not have permission to reject transfers."))

    trf = get_object_or_404(StockTransfer.all_tenants, organization=org, pk=pk)
    reason = request.POST.get("rejection_reason", "").strip()
    try:
        services.reject_stock_transfer(organization=org, transfer=trf, reason=reason, actor=request.user)
        messages.warning(request, _("Transfer %(num)s rejected.") % {"num": trf.transfer_number})
    except Exception as exc:
        messages.error(request, str(exc))

    return redirect("warehouses:transfer_detail", pk=pk)


@login_required
@require_http_methods(["POST"])
def transfer_dispatch_view(request: HttpRequest, pk: int) -> HttpResponse:
    """Dispatch shipment: sender verification, carrier details, and outbound movement ledger posting."""
    org = _get_org(request)
    if not _can_manage(request.user, org):
        raise PermissionDenied(_("You do not have permission to dispatch transfers."))

    trf = get_object_or_404(StockTransfer.all_tenants, organization=org, pk=pk)
    carrier = request.POST.get("carrier", "").strip()
    tracking = request.POST.get("tracking_number", "").strip()

    try:
        services.dispatch_stock_transfer(
            organization=org,
            transfer=trf,
            carrier=carrier,
            tracking_number=tracking,
            actor=request.user,
        )
        messages.success(
            request,
            _("Transfer %(num)s dispatched. Outbound stock movement recorded in ledger.")
            % {"num": trf.transfer_number},
        )
    except Exception as exc:
        messages.error(request, str(exc))

    return redirect("warehouses:transfer_detail", pk=pk)


@login_required
@require_http_methods(["POST"])
def transfer_receive_view(request: HttpRequest, pk: int) -> HttpResponse:
    """Intake intake verification: receiver dual sign-off, damage/loss adjustment, and inbound ledger posting."""
    org = _get_org(request)
    if not _can_manage(request.user, org):
        raise PermissionDenied(_("You do not have permission to receive transfers."))

    trf = get_object_or_404(StockTransfer.all_tenants, organization=org, pk=pk)
    notes = request.POST.get("receive_notes", "").strip()

    # Build receipt lines from line inputs
    lines = list(trf.lines.all())
    receipt_lines = []
    for line in lines:
        prefix = f"line_{line.id}_"
        recv_str = request.POST.get(f"{prefix}received")
        dmg_str = request.POST.get(f"{prefix}damaged", "0")
        mis_str = request.POST.get(f"{prefix}missing", "0")

        if recv_str is not None:
            with contextlib.suppress(InvalidOperation, ValueError):
                receipt_lines.append(
                    {
                        "line_id": line.id,
                        "quantity_received": Decimal(recv_str),
                        "quantity_damaged": Decimal(dmg_str or "0"),
                        "quantity_missing": Decimal(mis_str or "0"),
                    }
                )

    try:
        services.receive_stock_transfer(
            organization=org,
            transfer=trf,
            receipt_lines=receipt_lines or None,
            notes=notes,
            actor=request.user,
        )
        messages.success(
            request,
            _("Transfer %(num)s intake received and verified. Inbound stock movement recorded in ledger.")
            % {"num": trf.transfer_number},
        )
    except Exception as exc:
        messages.error(request, str(exc))

    return redirect("warehouses:transfer_detail", pk=pk)


@login_required
@require_http_methods(["POST"])
def transfer_cancel_view(request: HttpRequest, pk: int) -> HttpResponse:
    """Cancel a transfer before dispatch."""
    org = _get_org(request)
    if not _can_manage(request.user, org):
        raise PermissionDenied(_("You do not have permission to cancel transfers."))

    trf = get_object_or_404(StockTransfer.all_tenants, organization=org, pk=pk)
    try:
        services.cancel_stock_transfer(organization=org, transfer=trf, actor=request.user)
        messages.info(request, _("Transfer %(num)s cancelled.") % {"num": trf.transfer_number})
    except Exception as exc:
        messages.error(request, str(exc))

    return redirect("warehouses:transfer_detail", pk=pk)
