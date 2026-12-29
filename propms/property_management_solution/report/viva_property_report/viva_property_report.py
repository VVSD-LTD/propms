import frappe

from propms.property_management_solution.report.viva_report_data import filter_values


def execute(filters=None):
    columns = get_columns(filters)
    data = get_data(filters)
    return columns, data


def get_columns(filters):
    """Define columns based on report type"""
    # report_type = filters.get("report_type", "Active Properties")
    
    # if report_type == "Active Properties":
    return [
        {
            "fieldname": "floor_no",
            "label": "Floor No",
            "fieldtype": "Int",
            "width": 80,
            "hidden": 1,
        },
        {
            "fieldname": "property",
            "label": "Property",
            "fieldtype": "Link",
            "options": "Property",
            "width": 200
        },
        {
            "fieldname": "unit_owner",
            "label": "Property Owner",
            "fieldtype": "Data",
            "width": 200
        },
        {
            "fieldname": "type",
            "label": "Property Type",
            "fieldtype": "Link",
            "options": "Unit Type",
            "width": 150
        },
        {
            "fieldname": "bedroom",
            "label": "Bedroom",
            "fieldtype": "Int",
            "width": 100
        },
        {
            "fieldname": "carpet_area",
            "label": "Carpet Area",
            "fieldtype": "Float",
            "width": 120
        },
        {
            "fieldname": "builtup_area",
            "label": "Built Up Area",
            "fieldtype": "Float",
            "width": 120
        },
        {
            "fieldname": "marketing_status",
            "label": "Marketing Status",
            "fieldtype": "Data",
            "width": 150
        },
        {
            "fieldname": "property_status",
            "label": "Property Status",
            "fieldtype": "Data",
            "width": 150
        },
        {
            "fieldname": "lease_name",
            "label": "Lease Name",
            "fieldtype": "Link",
            "options": "Lease",
            "width": 160
        },
        {
            "fieldname": "lease_customer",
            "label": "Lease Customer",
            "fieldtype": "Link",
            "options": "Customer",
            "width": 180
        },
        {
            "fieldname": "pos_customer",
            "label": "POS Customer",
            "fieldtype": "Link",
            "options": "Customer",
            "width": 180
        },
        {
            "fieldname": "lease_start_date",
            "label": "Lease Start Date",
            "fieldtype": "Date",
            "width": 140
        },
        {
            "fieldname": "lease_end_date",
            "label": "Lease End Date",
            "fieldtype": "Date",
            "width": 140
        },
        {
            "fieldname": "cost_center",
            "label": "Cost Center",
            "fieldtype": "Link",
            "options": "Cost Center",
            "width": 150
        },
        {
            "fieldname": "security_deposit_currency",
            "label": "Security Deposit Currency",
            "fieldtype": "Link",
            "options": "Currency",
            "width": 180,
            "hidden": 1
        },
        {
            "fieldname": "security_deposit",
            "label": "Security Deposit Amount",
            "fieldtype": "Currency",
            "options": "security_deposit_currency",
            "width": 190
        },
        {
            "fieldname": "security_status",
            "label": "Security Status",
            "fieldtype": "Data",
            "width": 180
        },
        {
            "fieldname": "remarks",
            "label": "Remarks",
            "fieldtype": "Small Text",
            "width": 200
        }
    ]


def get_data(filters):
    """Fetch data based on filters"""
    report_type = filters.get("report_type", "Active Properties")
    property_type = filters.get("property_type", "All")
    
    # if report_type == "Active Properties":
    return get_active_properties_data(filters, property_type)
    # else:
    #     return get_empty_properties_data(filters, property_type)


def sql_in_values(values):
    """Quote filter values for an SQL IN list."""
    return ", ".join("'" + frappe.db.escape(str(value))[1:-1] + "'" for value in values)


def get_active_properties_data(filters, property_type):
    """Query for active properties with leases"""
    from_date = filters.get("from_date")
    to_date = filters.get("to_date")

    conditions = []
    if property_type and property_type != "All":
        conditions.append(f"p.type = '{property_type}'")

    statuses = filter_values(filters, "property_status")
    if statuses:
        conditions.append(f"p.status IN ({sql_in_values(statuses)})")

    marketing_statuses = filter_values(filters, "marketing_status")
    if marketing_statuses:
        conditions.append(f"p.marketing_status IN ({sql_in_values(marketing_statuses)})")

    where_clause = f"AND {' AND '.join(conditions)}" if conditions else ""

    query = f"""
        SELECT
            p.floor_no,
            p.name AS property,
            p.unit_owner,
            p.company,
            p.cost_center,
            p.type,
            p.bedroom,
            p.remarks,
            p.carpet_area,
            p.builtup_area,
            p.status AS property_status,
            p.marketing_status,
            l.name AS lease_name,
            l.lease_customer,
            l.customer AS pos_customer,
            l.start_date AS lease_start_date,
            l.end_date AS lease_end_date,
            l.security_deposit_currency,
            l.security_deposit,
            l.security_status
        FROM `tabProperty` p
        LEFT JOIN `tabLease` l ON l.property = p.name
            AND l.lease_status = 'Active'
            AND l.name = (
                SELECT ml.name
                FROM `tabLease` ml
                WHERE ml.property = p.name
                  AND ml.lease_status = 'Active'
                ORDER BY ml.start_date DESC, ml.creation DESC
                LIMIT 1
            )
        WHERE p.name != ''
        {where_clause}
        ORDER BY p.floor_no ASC, p.name ASC
    """

    return frappe.db.sql(query, {"from_date": from_date, "to_date": to_date}, as_dict=1)


def get_empty_properties_data(filters, property_type):
    """Query for empty/available properties"""
    conditions = ["p.type != 'Common Area'"]
    conditions.append("(p.marketing_status IN ('Available', 'Vacating', 'Booked') OR p.marketing_status IS NULL)")
    
    if property_type and property_type != "All":
        conditions.append(f"p.type = '{property_type}'")
    
    where_clause = " AND ".join(conditions)
    
    query = f"""
        SELECT 
            p.name AS property,
            p.unit_owner,
            p.bedroom,
            p.type,
            p.builtup_area,
            p.carpet_area,
            p.marketing_status,
            p.remarks
        FROM `tabProperty` p
        WHERE {where_clause}
        AND p.status != 'Removed'
        ORDER BY p.name
    """
    
    return frappe.db.sql(query, as_dict=1)