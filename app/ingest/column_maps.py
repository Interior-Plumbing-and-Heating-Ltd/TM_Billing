"""Configurable column mappings for each import source.

Each entry maps a canonical field -> list of acceptable header names
(matched case-insensitively). Add header variants here as new exports appear;
no code changes needed. Editable at runtime via data/column_maps.json.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..database import DATA_DIR

# kind: one of time / equipment / material / dailylog
DEFAULT_MAPS: dict[str, dict] = {
    # ---- Procore Timecard / Timesheet export ----
    "procore_time": {
        "kind": "time",
        "columns": {
            "work_date": ["Date", "Work Date", "Timecard Date", "Date Worked"],
            "resource": ["Employee", "Worker", "Name", "Employee Name", "Full Name"],
            "class_name": ["Cost Code Class", "Classification", "Trade", "Craft", "Employee Type", "Class"],
            "phase_code": ["Cost Code", "Phase Code", "Phase", "Cost Code / Phase", "WBS Code"],
            "quantity": ["Hours", "Total Hours", "Qty", "Reg Hours", "Regular Hours"],
            "cost_rate": ["Rate", "Cost Rate", "Hourly Rate", "Base Rate"],
            "description": ["Description", "Notes", "Sub Job", "Lunch"],
            "external_id": ["Timecard Entry ID", "ID", "Entry ID"],
            # overtime handling: a single time-type column OR split hour columns
            "rate_type": ["Time Type", "Pay Type", "Rate Type", "Time Category", "Timecard Time Type"],
            "hours_reg": ["Reg Hours", "Regular Hours", "ST Hours", "Straight Time Hours"],
            "hours_ot": ["OT Hours", "Overtime Hours", "OT Hrs", "Overtime"],
            "hours_dt": ["DT Hours", "Double Time Hours", "Double-time Hours", "DT Hrs", "Doubletime Hours"],
        },
    },
    # ---- Procore Equipment / Production Timesheet ----
    "procore_equipment": {
        "kind": "equipment",
        "columns": {
            "work_date": ["Date", "Work Date", "Log Date"],
            "resource": ["Equipment", "Equipment Name", "Asset", "Unit"],
            "class_name": ["Equipment Type", "Category", "Class"],
            "phase_code": ["Cost Code", "Phase Code", "Phase", "WBS Code"],
            "quantity": ["Hours", "Qty", "Quantity", "Hours Used", "Operating Hours"],
            "unit": ["Unit", "UOM"],
            "cost_rate": ["Rate", "Cost Rate", "Hourly Rate"],
            "description": ["Description", "Notes"],
            "external_id": ["ID", "Entry ID", "Record ID"],
        },
    },
    # ---- Procore Daily Log ----
    "procore_dailylog": {
        "kind": "dailylog",
        "columns": {
            "log_date": ["Date", "Log Date", "Daily Log Date"],
            "author": ["Created By", "Author", "Submitted By", "Superintendent"],
            "manpower": ["Manpower", "Workers", "Headcount", "# Workers", "Total Workers"],
            "weather": ["Weather", "Conditions", "Weather Conditions"],
            "notes": ["Notes", "Comments", "Description", "Work Performed", "Log Notes"],
            "external_id": ["ID", "Log ID", "Daily Log ID"],
        },
    },
    # ---- Procore Resource Planning (Workforce Planning) assignments/requests export ----
    # Forward-looking manpower, not cost: who is booked (or requested) on which
    # job for which dates. Used by the manpower-loading workbook.
    "procore_resource_planning": {
        "kind": "assignment",
        "columns": {
            "external_id": ["ID", "Assignment ID", "Request ID", "Record ID"],
            "kind": ["Type", "Record Type", "Assignment Type", "Assignment/Request"],
            "project_name": ["Project", "Project Name", "Job", "Job Name"],
            "project_number": ["Project Number", "Project #", "Job Number", "Job #", "Number"],
            "procore_project_id": ["Procore Project ID", "Project ID"],
            "person_name": ["Person", "Name", "Resource", "Employee", "Assigned To",
                            "Worker", "Full Name"],
            "person_external_id": ["Person ID", "Resource ID", "Employee ID"],
            "employee_number": ["Employee Number", "Payroll ID", "Employee No"],
            "job_title": ["Job Title", "Position", "Classification", "Role", "Craft", "Title"],
            "trade_group": ["Group", "Groups", "Trade", "Category", "Team"],
            "status": ["Status", "Assignment Status", "Request Status"],
            "start_date": ["Start Date", "Start", "From", "Starts", "Start Day"],
            "end_date": ["End Date", "End", "To", "Ends", "End Day"],
            "hours_per_day": ["Hours Per Day", "Hours/Day", "Daily Hours", "Hours"],
            "percent_allocation": ["Percent Allocation", "Allocation", "% Allocation",
                                   "Percent", "Allocation %"],
            "workers": ["Quantity", "Qty", "Workers", "# Workers", "Requested",
                        "Number of Workers"],
            "notes": ["Notes", "Note", "Comment", "Comments", "Description"],
        },
    },
    # ---- Viewpoint Spectrum job-cost / actuals export (labour, material, etc.) ----
    "spectrum": {
        "kind": "material",  # default; overridden by category column if present
        "columns": {
            "work_date": ["Trans Date", "Transaction Date", "Date", "Posting Date"],
            "phase_code": ["Phase", "Phase Code", "Cost Code", "Phase/Cost Code"],
            "category": ["Cost Type", "Category", "Cost Category", "Type"],
            "description": ["Description", "Trans Desc", "Item Description"],
            "resource": ["Employee", "Item", "Resource", "Name"],
            "quantity": ["Units", "Qty", "Hours", "Quantity"],
            "unit": ["UM", "UOM", "Unit"],
            "cost_rate": ["Unit Cost", "Rate", "Cost Rate"],
            "cost_amount": ["Amount", "Actual Cost", "Cost", "Total Cost", "Ext Cost"],
            "vendor": ["Vendor", "Vendor Name"],
            "reference": ["PO", "PO Number", "Reference", "Invoice", "Batch"],
            "external_id": ["Trans ID", "Transaction ID", "GL Ref", "Seq"],
        },
    },
    # ---- Viewpoint Spectrum LABOUR ACTUALS (posted payroll cost) ----
    # Cost-only: brings actual $ to reconcile against Procore's estimated labour.
    "spectrum_labour": {
        "kind": "labour_actual",
        "columns": {
            "work_date": ["Trans Date", "Transaction Date", "Date", "Posting Date", "Week Ending", "Pay Period End"],
            "phase_code": ["Phase", "Phase Code", "Cost Code", "Phase/Cost Code"],
            "resource": ["Employee", "Employee Name", "Name", "Craft", "Wage Code"],
            "class_name": ["Classification", "Craft", "Trade", "Class"],
            "quantity": ["Hours", "Reg Hours", "Units", "Qty"],
            "cost_amount": ["Amount", "Actual Cost", "Cost", "Total Cost", "Labour Cost", "Ext Cost", "Burdened Cost"],
            "reference": ["Batch", "Payroll", "PR Batch", "Period", "Reference"],
            "external_id": ["Trans ID", "Transaction ID", "Seq", "GL Ref"],
        },
    },
    # ---- Kojo (material procurement) export ----
    "kojo": {
        "kind": "material",
        "columns": {
            "work_date": ["Order Date", "Date", "Received Date", "Invoice Date"],
            "phase_code": ["Cost Code", "Phase", "Phase Code", "Tag"],
            "description": ["Item", "Description", "Material", "Item Description"],
            "resource": ["Item", "SKU", "Manufacturer"],
            "quantity": ["Qty", "Quantity", "Ordered Qty", "Received Qty"],
            "unit": ["UOM", "Unit", "UM"],
            "cost_rate": ["Unit Price", "Unit Cost", "Price"],
            "cost_amount": ["Extended", "Ext Price", "Total", "Amount", "Line Total"],
            "vendor": ["Vendor", "Supplier", "Vendor Name"],
            "reference": ["PO", "PO Number", "Order Number", "Requisition"],
            "external_id": ["Line ID", "ID", "PO Line"],
        },
    },
    # ---- BuildCentrix / Webduct labour hours export ----
    "buildcentrix": {
        "kind": "time",
        "columns": {
            "work_date": ["Date", "Work Date", "Shift Date"],
            "resource": ["Employee", "Worker", "Name"],
            "class_name": ["Trade", "Classification", "Craft", "Class"],
            "phase_code": ["Cost Code", "Phase", "Phase Code", "Task"],
            "quantity": ["Hours", "Total Hours", "Qty"],
            "cost_rate": ["Rate", "Cost Rate"],
            "description": ["Description", "Task", "Notes"],
            "external_id": ["ID", "Record ID"],
            "rate_type": ["Time Type", "Pay Type", "Rate Type"],
            "hours_reg": ["Reg Hours", "Regular Hours", "ST Hours"],
            "hours_ot": ["OT Hours", "Overtime Hours", "OT Hrs"],
            "hours_dt": ["DT Hours", "Double Time Hours", "DT Hrs"],
        },
    },
    # ---- Generic drop-in (last resort; same canonical names) ----
    "generic": {
        "kind": "material",
        "columns": {
            "work_date": ["Date", "Work Date", "Trans Date"],
            "phase_code": ["Phase Code", "Phase", "Cost Code"],
            "category": ["Category", "Cost Type", "Type"],
            "description": ["Description", "Item", "Notes"],
            "resource": ["Resource", "Employee", "Item", "Name"],
            "class_name": ["Class", "Trade", "Classification"],
            "quantity": ["Qty", "Quantity", "Hours", "Units"],
            "unit": ["Unit", "UOM", "UM"],
            "cost_rate": ["Unit Cost", "Rate", "Cost Rate"],
            "cost_amount": ["Amount", "Cost", "Total", "Ext Cost"],
            "vendor": ["Vendor", "Supplier"],
            "reference": ["PO", "Reference", "Ref"],
            "external_id": ["ID", "External ID"],
        },
    },
}

# time-type text -> ST/OT/DT/BL
RATE_TYPE_TEXT = {
    "regular": "ST", "reg": "ST", "st": "ST", "straight": "ST", "straight time": "ST",
    "straight-time": "ST", "normal": "ST", "r": "ST",
    "overtime": "OT", "ot": "OT", "over time": "OT", "time and a half": "OT",
    "1.5x": "OT", "1.5": "OT",
    "double": "DT", "doubletime": "DT", "double time": "DT", "double-time": "DT",
    "dt": "DT", "2x": "DT", "2.0": "DT",
    "blended": "BL", "bl": "BL",
}

# Spectrum cost-type text -> our L/M/E/S/O category
SPECTRUM_CATEGORY = {
    "l": "L", "labor": "L", "labour": "L", "lab": "L",
    "m": "M", "material": "M", "mat": "M",
    "e": "E", "equipment": "E", "equip": "E",
    "s": "S", "sub": "S", "subcontract": "S", "subcontractor": "S",
    "o": "O", "other": "O", "burden": "O",
}

_OVERRIDE = DATA_DIR / "column_maps.json"


def get_maps() -> dict:
    """Return default maps merged with any user overrides in data/column_maps.json."""
    maps = json.loads(json.dumps(DEFAULT_MAPS))  # deep copy
    if _OVERRIDE.exists():
        try:
            user = json.loads(_OVERRIDE.read_text(encoding="utf-8"))
            for src, cfg in user.items():
                maps.setdefault(src, {}).update(cfg)
        except Exception:
            pass
    return maps


def source_list() -> list[str]:
    return list(get_maps().keys())
