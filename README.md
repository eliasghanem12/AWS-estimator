# Mindware — Natural-Language AWS VM Pricer

Type a plain-English sizing request, get an AWS EC2 cost estimate.

> `"give the price of 8 VMs with 4 vCPU and 8 GB RAM in UAE, storage 100 GB"`
> → ranked instance table + monthly total (On-Demand and 1-yr RI)

Built by the Mindware Cloud Unit. Runs as a CLI or as a website behind per-user login.

---

## How it works

The AWS Price List Query API can't search by spec — it only prices a *named*
instance type. So the tool uses two AWS APIs:

1. **EC2 `DescribeInstanceTypes`** (regional) → vCPU + memory for every type in the Region.
2. **Pricing `GetProducts`** → On-Demand + Reserved price for the candidate types.

A Bedrock (Claude) layer turns the sentence into structured parameters
(`qty, vcpu, ram_gb, region, os, storage_gb`); deterministic code does the pricing.
**The model never produces the price** — it only parses the request.

```
 sentence ──► Bedrock parse ──► {qty,vcpu,ram_gb,region,os,storage} ──► engine ──► estimate
                                  EC2 DescribeInstanceTypes  +  Pricing GetProducts
```

## Repo structure

```
.
├── main.tf                 # Terraform: Cognito + Lambda + HTTP API + S3/CloudFront
├── requirements.txt        # boto3
├── src/
│   ├── aws_vm_pricer.py     # pricing engine (discover → price → rank)
│   ├── nl_pricer.py         # natural-language layer (Bedrock + regex fallback)
│   └── handler.py           # Lambda entrypoint (JSON API)
├── frontend/
│   └── index.html           # login (Cognito) + query UI, single file
└── docs/
    └── MW_NL_AWS_Pricer_BuildGuide.docx   # full engineering build guide
```

## Quickstart — CLI (local)

```bash
pip install -r requirements.txt
# explicit spec:
python src/aws_vm_pricer.py --vcpu 8 --ram 32 --region me-central-1
# natural language (needs Bedrock access):
python src/nl_pricer.py "8 VMs, 4 vCPU 8 GB RAM, UAE, 100 GB storage"
```

Requires AWS credentials with `ec2:DescribeInstanceTypes`, `pricing:GetProducts`,
and (for the NL path) `bedrock:InvokeModel`.

## Quickstart — Web (deploy)

```bash
terraform init
terraform apply          # outputs: pool id, client id, api url, CloudFront url

# create a user (public sign-up is disabled by design)
aws cognito-idp admin-create-user \
  --user-pool-id <cognito_user_pool_id> \
  --username gokul --temporary-password 'Temp#2026!' --message-action SUPPRESS

# paste the four TF outputs into the CONFIG block at the top of frontend/index.html,
# then publish and refresh the CDN
aws s3 cp frontend/index.html s3://<site_bucket>/index.html
aws cloudfront create-invalidation --distribution-id <id> --paths "/*"
```

Open the CloudFront URL, sign in (you'll set a real password on first login), query.

## Configuration

| Where | Setting | Notes |
|-------|---------|-------|
| `frontend/index.html` → `CONFIG` | region, userPoolId, clientId, apiUrl | from `terraform output` |
| `main.tf` vars | `region`, `bedrock_region`, `bedrock_model` | defaults: me-central-1 / us-east-1 |
| Lambda env | `BEDROCK_REGION`, `BEDROCK_MODEL_ID`, `ALLOW_ORIGIN` | override without code edits |

Confirm the current Bedrock model ID / inference-profile for your account before deploying.

## Known limits

- **No Savings Plans** from the Price List Query API (RI is fine). For SP, use the Price List Bulk API.
- **List prices only** — no EDP/PPA. Apply Mindware markup at a quote layer.

## Security notes

- The SPA app client has **no client secret** (correct for a browser app).
- Before sharing the link: tighten CORS / `ALLOW_ORIGIN` from `*` to the CloudFront URL,
  and scope `bedrock:InvokeModel` to the specific model ARN.
- No public sign-up — users are created by an admin only.

## Documentation

Full build guide (architecture, gotchas, validation, deploy steps) in
[`docs/MW_NL_AWS_Pricer_BuildGuide.docx`](docs/MW_NL_AWS_Pricer_BuildGuide.docx).

---

*Internal Mindware Cloud Unit tool. AWS list pricing is informational only.*
