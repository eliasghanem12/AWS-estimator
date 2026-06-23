"""
handler.py — API Gateway (HTTP API, payload v2) Lambda entrypoint.

Packaged alongside aws_vm_pricer.py and nl_pricer.py in the Lambda zip (src/).
Receives  POST /estimate  { "query": "8 VMs 4 vCPU 8GB UAE 100GB storage" }
Returns   structured JSON the frontend renders.

The route is protected by a Cognito JWT authorizer at API Gateway, so by the
time a request reaches this code the caller is already authenticated.
"""

import json
import os

# Lambda's only writable path is /tmp — point the engine's catalogue cache there.
import aws_vm_pricer
aws_vm_pricer.CACHE_DIR = "/tmp/pricer_cache"

import nl_pricer
# Let Terraform/Lambda env vars override the Bedrock config without code edits.
nl_pricer.BEDROCK_REGION = os.environ.get("BEDROCK_REGION", nl_pricer.BEDROCK_REGION)
nl_pricer.MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", nl_pricer.MODEL_ID)

from aws_vm_pricer import estimate
from nl_pricer import parse_query

CORS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": os.environ.get("ALLOW_ORIGIN", "*"),
    "Access-Control-Allow-Headers": "authorization,content-type",
    "Access-Control-Allow-Methods": "POST,OPTIONS",
}


def _resp(status, body):
    return {"statusCode": status, "headers": CORS, "body": json.dumps(body)}


def handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}")
        query = (body.get("query") or "").strip()
        if not query:
            return _resp(400, {"error": "Missing 'query' in request body."})

        params, source = parse_query(query)
        params.setdefault("os", "Linux")
        params.setdefault("family", None)

        rows, storage_month, ebs_rate, os_attr = estimate(
            vcpu=params["vcpu"], ram_gb=params["ram_gb"], region=params["region"],
            os_name=params["os"], storage_gb=params["storage_gb"],
            qty=params["qty"], family=params.get("family"),
        )

        candidates = [{
            "type": r["type"], "vcpu": r["vcpu"], "mem_gb": r["mem"],
            "on_demand_hourly": round(r["od_hr"], 4),
            "on_demand_monthly": round(r["od_mo"], 2),
            "ri_1yr_monthly": round(r["ri_mo"], 2) if r["ri_mo"] is not None else None,
        } for r in rows]

        out = {
            "query": query,
            "parsed": params,
            "parse_source": source,          # "bedrock" or "regex"
            "region": params["region"],
            "os": os_attr,
            "qty": params["qty"],
            "storage_gb": params["storage_gb"],
            "storage_monthly": round(storage_month, 2),
            "candidates": candidates,
        }

        if rows:
            best = rows[0]
            out["best_fit"] = {
                "type": best["type"],
                "vcpu": best["vcpu"], "mem_gb": best["mem"],
                "compute_monthly": round(best["od_mo"], 2),
                "storage_monthly": round(storage_month, 2),
                "total_on_demand_monthly": round(best["od_mo"] + storage_month, 2),
                "total_ri_1yr_monthly": (round(best["ri_mo"] + storage_month, 2)
                                          if best["ri_mo"] is not None else None),
            }

        return _resp(200, out)

    except Exception as e:  # noqa: BLE001
        return _resp(500, {"error": str(e)})
