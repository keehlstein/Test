# Python backend of a Dataiku STANDARD webapp (the `app` Flask object already exists there).
# UNTESTED outside Dataiku: adapt dataset names, then try it on a test project first.
#
# export_core.py must be reachable from the webapp: put it in the project library
# (Libraries > python) and import it as below.

import dataiku
from flask import request, jsonify, Response

from export_core import ASSET_TYPES, ID_COLUMNS, build_export, get_user_entities

DATASETS = {"BDD": "KPI_view_outputmodule"}   # one dataset per asset type
GOV_DATASET = "governance_uid_community"       # columns: uid, community (adapt the name)
SECRET_VAR = "export_signing_secret"           # project variable (better: a Dataiku secret)


def current_uid():
    """Identity comes from Dataiku, never from the browser payload."""
    client = dataiku.api_client()
    info = client.get_auth_info_from_browser_headers(dict(request.headers))
    return info["authIdentifier"]


def get_secret():
    return dataiku.get_custom_variables()[SECRET_VAR]


@app.route("/whoami")
def whoami():
    """TEMPORARY - to check what SSO gives you, then compare with the `uid` column. DELETE afterwards."""
    info = dataiku.api_client().get_auth_info_from_browser_headers(dict(request.headers))
    return jsonify({k: info.get(k) for k in ("authIdentifier", "associatedDSSUser", "authSource")})


@app.route("/me")
def me():
    """Used by the front end to show the allowed entities and the selectable columns."""
    uid = current_uid()
    gov = dataiku.Dataset(GOV_DATASET).get_dataframe()
    try:
        entities = get_user_entities(gov, uid)
    except PermissionError:
        return jsonify({"error": "not authorized"}), 403
    return jsonify({
        "entities": entities,
        "asset_types": {k: {"columns": v["columns"], "mandatory": ID_COLUMNS}
                        for k, v in ASSET_TYPES.items()},
    })


@app.route("/export", methods=["POST"])
def export():
    body = request.get_json(force=True)
    asset_type = body.get("asset_type")
    if asset_type not in ASSET_TYPES:
        return jsonify({"error": "unknown asset type"}), 400
    try:
        uid = current_uid()
        df = dataiku.Dataset(DATASETS[asset_type]).get_dataframe()
        gov = dataiku.Dataset(GOV_DATASET).get_dataframe()
        xlsx, report = build_export(
            df, gov, uid, asset_type,
            selected_columns=body.get("columns", []),
            secret=get_secret(),
            entity=body.get("entity"),
        )
    except PermissionError:
        return jsonify({"error": "not authorized"}), 403
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    # TODO: write `report` (export_id, uid, rows, entities, timestamp) to an audit dataset
    return Response(
        xlsx,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={asset_type}_{report['export_id'][:8]}.xlsx"},
    )