#!/usr/bin/env python3
"""
aws_vm_pricer.py
-----------------
Turn a VM *requirement* (vCPU / RAM / OS / region) into an AWS cost estimate.

The AWS Price List Query API can only price a known instance TYPE, not a spec.
So this tool does two steps:

  1. EC2 describe_instance_types (regional)  -> map every type to {vcpu, mem}
  2. Pricing get_products (Price List Query) -> On-Demand + 1yr RI price per type

It then ranks the tightest-fitting candidates by price and adds EBS storage.

Requirements:
    pip install boto3
    AWS creds with: ec2:DescribeInstanceTypes, pricing:GetProducts

Examples:
    python aws_vm_pricer.py --vcpu 8 --ram 32 --region me-central-1
    python aws_vm_pricer.py --vcpu 4 --ram 16 --os Windows --storage 200 --qty 3
    python aws_vm_pricer.py --instance-type m6i.xlarge --region eu-west-1
"""

import argparse
import json
import os
import sys

import boto3

HOURS_PER_MONTH = 730  # AWS convention

# The Pricing API is only hosted in a few regions. This is the CLIENT endpoint,
# independent of the region you are PRICING (that is handled by the regionCode filter).
PRICING_ENDPOINT_REGION = "us-east-1"

# OS string -> Pricing API 'operatingSystem' attribute value
OS_MAP = {
    "linux": "Linux",
    "windows": "Windows",
    "rhel": "RHEL",
    "suse": "SUSE",
}

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".aws_vm_pricer_cache")


# --------------------------------------------------------------------------- #
# Step 1: instance catalogue (vCPU / memory) for the target region
# --------------------------------------------------------------------------- #
def get_instance_catalog(region: str, refresh: bool = False) -> dict:
    """Return {instance_type: {'vcpu': int, 'mem_gb': float}} for `region`."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(CACHE_DIR, f"catalog_{region}.json")

    if not refresh and os.path.exists(cache_file):
        with open(cache_file) as f:
            return json.load(f)

    ec2 = boto3.client("ec2", region_name=region)
    catalog = {}
    paginator = ec2.get_paginator("describe_instance_types")
    for page in paginator.paginate():
        for it in page["InstanceTypes"]:
            catalog[it["InstanceType"]] = {
                "vcpu": it["VCpuInfo"]["DefaultVCpus"],
                "mem_gb": round(it["MemoryInfo"]["SizeInMiB"] / 1024, 2),
            }

    with open(cache_file, "w") as f:
        json.dump(catalog, f)
    return catalog


# --------------------------------------------------------------------------- #
# Step 2: candidate selection (local filter on the catalogue)
# --------------------------------------------------------------------------- #
def find_candidates(catalog, vcpu, ram_gb, family=None, max_results=20):
    """Tightest-fitting types that MEET OR EXCEED the requirement, cheapest-spec first."""
    hits = []
    for name, spec in catalog.items():
        if spec["vcpu"] >= vcpu and spec["mem_gb"] >= ram_gb:
            if family and not name.startswith(family + "."):
                continue
            hits.append((name, spec))
    # Smallest over-provision first -> the cheapest meeting-spec type sorts to the top.
    hits.sort(key=lambda x: (x[1]["vcpu"], x[1]["mem_gb"], x[0]))
    return hits[:max_results]


# --------------------------------------------------------------------------- #
# Step 3: pricing via the Price List Query API
# --------------------------------------------------------------------------- #
def _pricing_client():
    return boto3.client("pricing", region_name=PRICING_ENDPOINT_REGION)


def get_ec2_price(pricing, instance_type, region_code, os_name):
    """Return {'on_demand': $/hr, 'ri_1yr_no_upfront': $/hr or None}."""
    filters = [
        {"Type": "TERM_MATCH", "Field": "instanceType", "Value": instance_type},
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region_code},
        {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": os_name},
        {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
        {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
        {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
    ]
    resp = pricing.get_products(ServiceCode="AmazonEC2", Filters=filters, MaxResults=100)
    if not resp.get("PriceList"):
        return {"on_demand": None, "ri_1yr_no_upfront": None}

    prod = json.loads(resp["PriceList"][0])
    terms = prod.get("terms", {})

    on_demand = None
    for term in terms.get("OnDemand", {}).values():
        for pd in term["priceDimensions"].values():
            on_demand = float(pd["pricePerUnit"]["USD"])

    # Best-effort: 1yr Standard No-Upfront Reserved hourly rate, for cost-optimisation lines.
    ri = None
    for offer in terms.get("Reserved", {}).values():
        ta = offer.get("termAttributes", {})
        if (
            ta.get("LeaseContractLength") == "1yr"
            and ta.get("OfferingClass") == "standard"
            and ta.get("PurchaseOption") == "No Upfront"
        ):
            for pd in offer["priceDimensions"].values():
                if pd.get("unit") == "Hrs":
                    ri = float(pd["pricePerUnit"]["USD"])

    return {"on_demand": on_demand, "ri_1yr_no_upfront": ri}


def get_ebs_price(pricing, region_code, volume_type="gp3"):
    """$/GB-month for an EBS volume type. Returns None if not found."""
    filters = [
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region_code},
        {"Type": "TERM_MATCH", "Field": "productFamily", "Value": "Storage"},
        {"Type": "TERM_MATCH", "Field": "volumeApiName", "Value": volume_type},
    ]
    resp = pricing.get_products(ServiceCode="AmazonEC2", Filters=filters, MaxResults=10)
    for raw in resp.get("PriceList", []):
        prod = json.loads(raw)
        for term in prod.get("terms", {}).get("OnDemand", {}).values():
            for pd in term["priceDimensions"].values():
                return float(pd["pricePerUnit"]["USD"])
    return None


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def estimate(vcpu, ram_gb, region, os_name, storage_gb, qty, family,
             instance_type=None, refresh=False):
    pricing = _pricing_client()
    os_attr = OS_MAP[os_name.lower()]

    if instance_type:
        catalog = get_instance_catalog(region, refresh)
        spec = catalog.get(instance_type, {"vcpu": "?", "mem_gb": "?"})
        candidates = [(instance_type, spec)]
    else:
        catalog = get_instance_catalog(region, refresh)
        candidates = find_candidates(catalog, vcpu, ram_gb, family)
        if not candidates:
            print(f"No instance type in {region} meets {vcpu} vCPU / {ram_gb} GB"
                  + (f" in family '{family}'." if family else "."))
            sys.exit(1)

    ebs_rate = get_ebs_price(pricing, region) or 0.0
    storage_month = ebs_rate * storage_gb * qty

    rows = []
    for name, spec in candidates:
        p = get_ec2_price(pricing, name, region, os_attr)
        if p["on_demand"] is None:
            continue
        od_month = p["on_demand"] * HOURS_PER_MONTH * qty
        ri_month = p["ri_1yr_no_upfront"] * HOURS_PER_MONTH * qty if p["ri_1yr_no_upfront"] else None
        rows.append({
            "type": name, "vcpu": spec["vcpu"], "mem": spec["mem_gb"],
            "od_hr": p["on_demand"], "od_mo": od_month, "ri_mo": ri_month,
        })

    rows.sort(key=lambda r: r["od_mo"])
    return rows, storage_month, ebs_rate, os_attr


def print_report(rows, storage_month, ebs_rate, region, os_attr, storage_gb, qty):
    if not rows:
        print("No priced candidates returned. Check region/OS or refresh the catalogue.")
        return

    print(f"\nAWS On-Demand estimate  |  region={region}  OS={os_attr}  "
          f"qty={qty}  (730 h/mo)\n" + "-" * 78)
    hdr = f"{'#':<3}{'instance':<16}{'vCPU':>5}{'RAM':>7}{'$/hr':>10}{'OD $/mo':>12}{'1yr RI $/mo':>14}"
    print(hdr)
    print("-" * 78)
    for i, r in enumerate(rows, 1):
        ri = f"{r['ri_mo']:>14.2f}" if r["ri_mo"] is not None else f"{'n/a':>14}"
        print(f"{i:<3}{r['type']:<16}{r['vcpu']:>5}{r['mem']:>7}"
              f"{r['od_hr']:>10.4f}{r['od_mo']:>12.2f}{ri}")
    print("-" * 78)

    best = rows[0]
    print(f"\nStorage: {storage_gb} GB gp3 x{qty} @ ${ebs_rate:.4f}/GB-mo = ${storage_month:.2f}/mo")
    total_od = best["od_mo"] + storage_month
    print(f"\nBest fit: {best['type']} ({best['vcpu']} vCPU / {best['mem']} GB)")
    print(f"  Compute (On-Demand): ${best['od_mo']:>10.2f}/mo")
    print(f"  Storage            : ${storage_month:>10.2f}/mo")
    print(f"  TOTAL (On-Demand)  : ${total_od:>10.2f}/mo")
    if best["ri_mo"] is not None:
        total_ri = best["ri_mo"] + storage_month
        save = total_od - total_ri
        print(f"  TOTAL (1yr RI)     : ${total_ri:>10.2f}/mo   "
              f"(saves ${save:.2f}/mo, ~{save / total_od * 100:.0f}%)")
    print()


def main():
    ap = argparse.ArgumentParser(description="Estimate AWS EC2 cost from a VM requirement.")
    ap.add_argument("--vcpu", type=int, default=2)
    ap.add_argument("--ram", type=float, default=4, help="RAM in GB")
    ap.add_argument("--region", default="me-central-1", help="regionCode, e.g. me-central-1, eu-west-1")
    ap.add_argument("--os", default="Linux", choices=list(OS_MAP) + [k.capitalize() for k in OS_MAP])
    ap.add_argument("--storage", type=float, default=100, help="EBS gp3 GB per instance")
    ap.add_argument("--qty", type=int, default=1, help="number of identical VMs")
    ap.add_argument("--family", default=None, help="restrict to a family, e.g. m6i, c7g")
    ap.add_argument("--instance-type", default=None, help="price this exact type, skip spec search")
    ap.add_argument("--refresh", action="store_true", help="refresh the cached instance catalogue")
    args = ap.parse_args()

    rows, storage_month, ebs_rate, os_attr = estimate(
        args.vcpu, args.ram, args.region, args.os, args.storage,
        args.qty, args.family, args.instance_type, args.refresh,
    )
    print_report(rows, storage_month, ebs_rate, args.region, os_attr, args.storage, args.qty)


if __name__ == "__main__":
    main()
