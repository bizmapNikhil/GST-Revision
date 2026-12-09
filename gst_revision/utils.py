"""Core GST logic: work out place of supply, decide intra/inter-state,
and re-apply the right tax template + item tax templates."""

import json

import frappe
from frappe import _
from frappe.utils import cint, getdate, nowdate

# India Compliance fields that must never be copied to a new document
EINVOICE_FIELDS = (
	"irn",
	"ack_no",
	"ack_date",
	"signed_einvoice",
	"signed_qr_code",
	"einvoice_status",
	"ewaybill",
	"e_waybill_status",
	"eway_bill_validity",
	"qrcode_image",
)

# Categories that are always treated as inter-state (IGST)
ALWAYS_INTER_STATE = ("SEZ", "Overseas", "Deemed Export")


def get_settings():
	return frappe.get_cached_doc("GST Revision Settings")


def get_company_map(company):
	for row in get_settings().template_map or []:
		if row.company == company:
			return row
	return None


def get_state_from_address(address):
	"""Return (state_code, state_name) for an Address, or (None, None)."""
	if not address:
		return None, None

	meta = frappe.get_meta("Address")
	fields = ["state"] + [f for f in ("gstin", "gst_state_number", "gst_state") if meta.has_field(f)]
	addr = frappe.db.get_value("Address", address, fields, as_dict=True)
	if not addr:
		return None, None

	state_name = addr.get("gst_state") or addr.get("state")
	gstin = (addr.get("gstin") or "").strip().upper()
	if len(gstin) >= 2 and gstin[:2].isdigit():
		return gstin[:2], state_name
	if addr.get("gst_state_number"):
		return str(addr.gst_state_number).zfill(2), state_name
	return None, state_name


def get_company_state(doc):
	gstin = (doc.get("company_gstin") or "").strip()
	if len(gstin) >= 2 and gstin[:2].isdigit():
		return gstin[:2]
	return get_state_from_address(doc.get("company_address"))[0]


def get_place_of_supply(doc):
	"""Return (state_code, state_name) of the customer's place of supply."""
	basis = get_settings().place_of_supply_basis or "Shipping Address"
	if basis == "Shipping Address":
		candidates = [doc.get("shipping_address_name"), doc.get("customer_address")]
	else:
		candidates = [doc.get("customer_address")]

	for address in candidates:
		code, name = get_state_from_address(address)
		if code:
			return code, name

	gstin = (doc.get("billing_address_gstin") or "").strip()
	if len(gstin) >= 2 and gstin[:2].isdigit():
		return gstin[:2], None
	return None, None


def is_intra_state(doc):
	"""True = CGST+SGST, False = IGST, None = can't determine."""
	if doc.get("gst_category") in ALWAYS_INTER_STATE:
		return False
	company_state = get_company_state(doc)
	pos_code, _name = get_place_of_supply(doc)
	if not company_state or not pos_code:
		return None
	return company_state == pos_code


def _item_tax_template_for(item_code, category, posting_date):
	"""Find the Item Tax Template for this item + tax category
	(checks the item, its template item, then its item group)."""
	item = frappe.db.get_value("Item", item_code, ["variant_of", "item_group"], as_dict=True)
	if not item:
		return None

	parents = [("Item", item_code)]
	if item.variant_of:
		parents.append(("Item", item.variant_of))
	if item.item_group:
		parents.append(("Item Group", item.item_group))

	for parenttype, parent in parents:
		rows = frappe.get_all(
			"Item Tax",
			filters={"parenttype": parenttype, "parent": parent, "tax_category": category},
			fields=["item_tax_template", "valid_from"],
			order_by="valid_from desc",
		)
		for row in rows:
			if not row.valid_from or getdate(row.valid_from) <= getdate(posting_date):
				return row.item_tax_template
	return None


def _item_tax_rate_json(template):
	rows = frappe.get_all(
		"Item Tax Template Detail",
		filters={"parenttype": "Item Tax Template", "parent": template},
		fields=["tax_type", "tax_rate"],
	)
	return json.dumps({r.tax_type: r.tax_rate for r in rows})


def update_item_tax_templates(doc, category):
	posting_date = doc.get("posting_date") or nowdate()
	for item in doc.get("items") or []:
		if not item.item_code:
			continue
		template = _item_tax_template_for(item.item_code, category, posting_date)
		if template and template != item.get("item_tax_template"):
			item.item_tax_template = template
			item.item_tax_rate = _item_tax_rate_json(template)


def apply_gst(doc, force=False):
	"""Pick the intra/inter-state template for the invoice and rebuild taxes.

	force=False -> only touch taxes if the template actually needs to change.
	Returns True if anything was changed.
	"""
	row = get_company_map(doc.company)
	if not row:
		return False

	intra = is_intra_state(doc)
	if intra is None:
		return False

	template = row.intra_state_template if intra else row.inter_state_template
	category = row.intra_state_tax_category if intra else row.inter_state_tax_category
	changed = False

	if category and doc.meta.has_field("tax_category") and doc.tax_category != category:
		doc.tax_category = category
		changed = True

	if category:
		update_item_tax_templates(doc, category)

	if template and (force or doc.get("taxes_and_charges") != template):
		from erpnext.controllers.accounts_controller import get_taxes_and_charges

		doc.taxes_and_charges = template
		doc.set("taxes", [])
		for tax in get_taxes_and_charges("Sales Taxes and Charges Template", template):
			doc.append("taxes", tax)
		changed = True

	if doc.meta.has_field("place_of_supply"):
		code, name = get_place_of_supply(doc)
		if code:
			doc.place_of_supply = f"{code}-{name}" if name else code

	doc.calculate_taxes_and_totals()
	return changed


def is_enabled():
	return cint(get_settings().enabled)


def throw_if_disabled():
	if not is_enabled():
		frappe.throw(_("GST Revision is disabled. Enable it in GST Revision Settings."))
