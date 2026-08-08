import os
import ssl
import json
import urllib.request
import urllib.error

token = ""
account_ids = ""

with open('/opt/tigretrade/backend/.env', 'r') as f:
    for line in f:
        if line.startswith('METAAPI_TOKEN='):
            token = line.split('=', 1)[1].strip().strip('"').strip("'")
        elif line.startswith('METAAPI_ACCOUNT_IDS='):
            account_ids = line.split('=', 1)[1].strip().strip('"').strip("'")

account_id = account_ids.split(",")[0].strip() if account_ids else ""

output = f"Token length: {len(token)}\n"
output += f"Account ID: {account_id}\n\n"

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

regions = ['london', 'new-york', 'singapore', 'vancouver', 'tokyo']
success_region = None

for region in regions:
    url = f"https://mt-client-api-v1.{region}.agiliumtrade.ai/users/current/accounts/{account_id}/symbols/XAUUSD/current-price"
    headers = {
        "auth-token": token,
        "Content-Type": "application/json"
    }
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5, context=SSL_CTX) as resp:
            data = json.loads(resp.read().decode())
            output += f"SUCCESS in {region}: {data}\n"
            success_region = region
            break
    except urllib.error.HTTPError as e:
        output += f"FAILED in {region} ({e.code}): {e.read().decode()[:50]}\n"
    except Exception as e:
        output += f"ERROR in {region}: {e}\n"

with open('/tmp/metaapi_result.txt', 'w') as f:
    f.write(output)
