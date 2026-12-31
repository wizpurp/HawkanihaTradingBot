import os
import requests
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["TRADIER_SANDBOX_TOKEN"]

r = requests.get(
    "https://sandbox.tradier.com/v1/markets/options/chains",
    params={
        "symbol": "SPY",
        "expiration": "2026-06-23"
    },
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json"
    }
)

data = r.json()

for option in data["options"]["option"][:10]:
    print(option["symbol"])