import os
import requests
from dotenv import load_dotenv
import json

load_dotenv()
TOKEN = os.environ["TRADIER_SANDBOX_TOKEN"]

with open("config.json") as f:
    config = json.load(f)

symbol = config["symbol"]

r = requests.get(
    "https://sandbox.tradier.com/v1/markets/options/expirations",
    params={
        "symbol": symbol,
        "includeAllRoots": "true"
    },
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json"
    }
)

print(r.status_code)
print(r.text)