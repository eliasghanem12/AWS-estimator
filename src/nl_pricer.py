#!/usr/bin/env python3
"""
nl_pricer.py
------------
Natural-language front end for aws_vm_pricer.py.

    "give the price of 8 VMs with 4 vCPU and 8 GB RAM in UAE, storage 100 GB"
        -> Bedrock Claude parses to JSON
        -> aws_vm_pricer engine prices it
        -> ranked table + total

Requirements:
    pip install boto3
    aws_vm_pricer.py in the same folder
    AWS creds with: ec2:DescribeInstanceTypes, pricing:GetProducts,
                    bedrock:InvokeModel  (Converse)

Run:
    python nl_pricer.py "8 VMs, 4 vCPU 8 GB RAM, UAE, 100 GB storage"
    python nl_pricer.py            # then type the query at the prompt
"""

import json
import re
import sys

import boto3

from aws_vm_pricer import estimate, print_report, OS_MAP

# Bedrock runs the parse. me-central-1 may not host the model you want, so the
# parse region is independent of the region you are PRICING. Confirm the current
# model ID / inference-profile for your account before running.
BEDROCK_REGION = "us-east-1"
MODEL_ID = "anthropic.claude-3-5-haiku-20241022-v1:0"

# Spoken region/country -> AWS regionCode. Extend as needed.
REGION_HINTS = {
    "uae": "me-central-1", "dubai": "me-central-1", "abu dhabi": "me-central-1",
    "emirates": "me-central-1",
    "bahrain": "me-south-1",
    "israel": "il-central-1", "tel aviv": "il-central-1",
    "ireland": "eu-west-1", "frankfurt": "eu-central-1", "germany": "eu-central-1",
    "london": "eu-west-2", "paris": "eu-west-3",
    "virginia": "us-east-1", "n. virginia": "us-east-1", "ohio": "us-east-2",
    "oregon": "us-west-2", "california": "us-west-1",
    "singapore": "ap-southeast-1", "tokyo": "ap-northeast-1",
    "mumbai": "ap-south-1", "india": "ap-south-1",
}

SYSTEM_PROMPT = (
    "You convert a plain-English cloud sizing request into JSON for an AWS EC2 "
    "pricing tool. Return ONLY a JSON object, no markdown, no commentary. Schema:\n"
    '{"qty":int,"vcpu":int,"ram_gb":number,"storage_gb":number,'
    '"os":"Linux|Windows|RHEL|SUSE","region":"<aws regionCode>","family":null}\n'
    "Rules: qty = number of identical VMs (default 1). storage_gb is EBS GB per VM "
    "(default 100). os default Linux. Map spoken locations to an AWS regionCode "
    "(UAE/Dubai/Abu Dhabi -> me-central-1, Bahrain -> me-south-1, Ireland -> "
    "eu-west-1, Frankfurt -> eu-central-1, N. Virginia -> us-east-1, Singapore -> "
    "ap-southeast-1, Mumbai -> ap-south-1). If no location is given, use "
    "me-central-1. family is an EC2 family like 'm6i' only if the user names one, "
    "else null."
)


# --------------------------------------------------------------------------- #
# Parse: Bedrock first, regex fallback if Bedrock is unreachable
# --------------------------------------------------------------------------- #
def parse_with_bedrock(query: str) -> dict:
    client = boto3.client("bedrock-runtime", region_name=BEDROCK_REGION)
    resp = client.converse(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": query}]}],
        inferenceConfig={"maxTokens": 300, "temperature": 0},
    )
    text = resp["output"]["message"]["content"][0]["text"]
    text = text.replace("```json", "").replace("```", "").strip()
    return json.loads(text)


def parse_with_regex(query: str) -> dict:
    q = query.lower()

    def first_int(patterns, default):
        for p in patterns:
            m = re.search(p, q)
            if m:
                return int(m.group(1))
        return default

    qty = first_int([r"(\d+)\s*(?:vms?|instances?|servers?|nodes?)"], 1)
    vcpu = first_int([r"(\d+)\s*(?:vcpus?|cores?|cpus?)"], 2)
    ram = first_int([r"(\d+)\s*gb\s*(?:ram|memory)", r"(\d+)\s*(?:ram|memory)"], 4)
    storage = first_int([r"(\d+)\s*gb\s*(?:storage|disk|ebs|ssd)",
                         r"storage\D*(\d+)\s*gb"], 100)

    os_name = "Linux"
    for k in ("windows", "rhel", "suse"):
        if k in q:
            os_name = k.capitalize() if k != "rhel" else "RHEL"

    region = "me-central-1"
    for hint, code in REGION_HINTS.items():
        if hint in q:
            region = code
            break

    return {"qty": qty, "vcpu": vcpu, "ram_gb": ram, "storage_gb": storage,
            "os": os_name, "region": region, "family": None}


def parse_query(query: str) -> tuple[dict, str]:
    try:
        return parse_with_bedrock(query), "bedrock"
    except Exception as e:  # noqa: BLE001
        print(f"[bedrock parse unavailable: {e}; using regex fallback]\n", file=sys.stderr)
        return parse_with_regex(query), "regex"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main():
    query = " ".join(sys.argv[1:]).strip() or input("Describe what you need: ").strip()
    if not query:
        sys.exit("No query given.")

    params, source = parse_query(query)

    # Normalise / defaults
    params.setdefault("os", "Linux")
    params.setdefault("family", None)
    if params.get("os", "Linux").lower() not in OS_MAP:
        params["os"] = "Linux"

    print(f"\nParsed ({source}): {json.dumps(params)}")

    rows, storage_month, ebs_rate, os_attr = estimate(
        vcpu=params["vcpu"], ram_gb=params["ram_gb"], region=params["region"],
        os_name=params["os"], storage_gb=params["storage_gb"], qty=params["qty"],
        family=params.get("family"),
    )
    print_report(rows, storage_month, ebs_rate, params["region"], os_attr,
                 params["storage_gb"], params["qty"])


if __name__ == "__main__":
    main()
