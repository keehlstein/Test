"""
Export core: RLS + column selection + protected Excel generation.

No `dataiku` import here on purpose: the module can be unit-tested outside Dataiku.
The Dataiku-specific part (datasets, user identity) lives in webapp_backend.py.
"""
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from io import BytesIO

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill, Protection
from openpyxl.utils import get_column_letter

# ----------------------------------------------------------------------------
# CONFIG - TO CONFIRM / ADAPT
# ----------------------------------------------------------------------------

# Actual column names in KPI_view_outputmodule -> canonical names used below.
# Keys are my best reading of your list (typos included): adapt them to the real headers.
RENAME = {
    "asset Type": "Asset Type",
    "Data Domain Manager last name": "Data Domain Manager Last Name",
    "Data Domain Frist Name": "Data Domain Manager First Name",
    "Data DomainManager UserName": "Data Domain Manager Username",
    "Senio management validation date": "Senior Management Validation Date",
}

ID_COLUMNS = ["Asset Id", "Data Id"]   # always exported, never editable
# RLS mapping: column "BL" of the output module dataset  <->  column "community" of the users table.
# NB: the "Community" column of the output module is NOT used for the mapping (export display only).
ENTITY_COLUMN = "BL"

# Users table (UID -> BL): one row per (uid, community). Adapt to the real headers.
GOV_UID_COL = "uid"
GOV_ENTITY_COL = "community"

ASSET_TYPES = {
    "BDD": {
        "columns": [
            "Asset Id", "Data Id", "Name", "Full Name", "Community", "Domain", "Asset Type",
            "Data Domain Manager Last Name", "Data Domain Manager First Name",
            "Data Domain Manager Username", "Applicability",
            "Senior Management Validation Date", "Lead Filières",
        ],
        # Decision #1 of the deck: which columns can be modified. DEFAULT = my guess, to confirm.
        "editable": ["Name", "Applicability", "Senior Management Validation Date", "Lead Filières"],
    },
    # "DQR": {...}, "DQL": {...}, "DQIR": {...}  -> same structure
}

NAVY, TEAL, GREY = "1B2A41", "0F9D8A", "8A949C"


# ----------------------------------------------------------------------------
# Data preparation
# ----------------------------------------------------------------------------
def _n(value):
    """Normalized form used to compare BL values (ignores case and surrounding spaces)."""
    return str(value).strip().casefold()


def normalize_columns(df, asset_type):
    """Rename to canonical names and check every expected column (and the RLS column) is present."""
    df = df.rename(columns=RENAME)
    missing = [c for c in ASSET_TYPES[asset_type]["columns"] + [ENTITY_COLUMN] if c not in df.columns]
    if missing:
        raise ValueError(f"Missing columns in dataset: {missing}. Check the RENAME mapping.")
    return df


def get_user_entities(gov, uid):
    """Entities the user is allowed to see. Raises if none (deny by default)."""
    mask = gov[GOV_UID_COL].astype(str).str.strip().str.lower() == str(uid).strip().lower()
    entities = sorted(gov.loc[mask, GOV_ENTITY_COL].dropna().astype(str).unique())
    if not entities:
        raise PermissionError("User is not mapped to any entity.")
    return entities


def apply_rls(df, entities, entity=None):
    """Keep only the rows whose BL is one of the user's entities. `entity` narrows to one of them."""
    if entity is not None:
        if _n(entity) not in {_n(e) for e in entities}:
            raise PermissionError("Entity not allowed for this user.")
        entities = [entity]
    allowed = {_n(e) for e in entities}
    return df[df[ENTITY_COLUMN].fillna("").map(_n).isin(allowed)].copy()


def validate_columns(asset_type, selected):
    """Never trust the client: only known columns, ID columns always forced in."""
    allowed = ASSET_TYPES[asset_type]["columns"]
    unknown = [c for c in selected if c not in allowed]
    if unknown:
        raise ValueError(f"Unknown columns: {unknown}")
    chosen = set(selected) | set(ID_COLUMNS)
    return [c for c in allowed if c in chosen]  # keeps the canonical order


# ----------------------------------------------------------------------------
# Signature (lets the import detect a tampered or foreign file)
# ----------------------------------------------------------------------------
def sign(secret, export_id, uid, asset_type, asset_ids):
    msg = "|".join([export_id, str(uid), asset_type, ",".join(sorted(map(str, asset_ids)))])
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def read_meta(xlsx_bytes):
    """Read the hidden _meta sheet of an exported file (used by the import)."""
    wb = load_workbook(BytesIO(xlsx_bytes), read_only=True)
    if "_meta" not in wb.sheetnames:
        raise ValueError("Not an exported file: _meta sheet missing.")
    return {k: v for k, v in wb["_meta"].iter_rows(values_only=True) if k}


def verify_signature(secret, meta, asset_ids):
    """True only if the Asset Ids are exactly those that were exported."""
    expected = sign(secret, meta["export_id"], meta["uid"], meta["asset_type"], asset_ids)
    return hmac.compare_digest(expected, str(meta["signature"]))


# ----------------------------------------------------------------------------
# Excel generation
# ----------------------------------------------------------------------------
def build_export(df, gov, uid, asset_type, selected_columns, secret, entity=None):
    """
    Returns (xlsx_bytes, report).
    Order matters: RLS first, then column selection, then file generation.
    """
    cfg = ASSET_TYPES[asset_type]
    entities = get_user_entities(gov, uid)
    data = apply_rls(normalize_columns(df, asset_type), entities, entity)
    cols = validate_columns(asset_type, selected_columns)
    data = data[cols].astype(object).where(data[cols].notna(), None)
    editable = [c for c in cols if c in cfg["editable"]]

    wb = Workbook()
    ws = wb.active
    ws.title = asset_type
    ws.append(cols)
    for row in data.itertuples(index=False):
        ws.append(list(row))

    # Header colours: teal = editable, navy = read-only
    for j, name in enumerate(cols, start=1):
        c = ws.cell(row=1, column=j)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=TEAL if name in editable else NAVY)
        c.alignment = Alignment(vertical="center")
        width = max([len(str(name))] + [len(str(v)) for v in data[name].head(200)]) + 2
        ws.column_dimensions[get_column_letter(j)].width = min(width, 50)

    # Soft guard: lock everything except editable data cells (real control = server-side import checks)
    n = len(data)
    for name in editable:
        j = cols.index(name) + 1
        for r in range(2, n + 2):
            ws.cell(row=r, column=j).protection = Protection(locked=False)
    ws.protection.sheet = True
    ws.protection.autoFilter = False   # allow filtering and sorting
    ws.protection.sort = False
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{n + 1}"
    ws.freeze_panes = "A2"

    # Hidden metadata sheet read by the import
    export_id = str(uuid.uuid4())
    meta = {
        "export_id": export_id,
        "uid": uid,
        "asset_type": asset_type,
        "entities": json.dumps(entities if entity is None else [entity]),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "columns": json.dumps(cols),
        "editable_columns": json.dumps(editable),
        "row_count": n,
        "signature": sign(secret, export_id, uid, asset_type, data["Asset Id"].tolist()),
    }
    wm = wb.create_sheet("_meta")
    for k, v in meta.items():
        wm.append([k, v])
    wm.sheet_state = "hidden"

    buf = BytesIO()
    wb.save(buf)
    report = {"export_id": export_id, "rows": n, "entities": entities,
              "columns": cols, "editable": editable}
    return buf.getvalue(), report
