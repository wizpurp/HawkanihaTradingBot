import os
import requests
from dotenv import load_dotenv
import json

# Load config
with open("config.json", "r") as f:
    config = json.load(f)

load_dotenv()
TOKEN = os.environ["TRADIER_SANDBOX_TOKEN"]
SYMBOL = config["symbol"]

headers = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json"
}

r = requests.get(
    f"https://sandbox.tradier.com/v1/markets/quotes?symbols={SYMBOL}",
    headers=headers
)

print(r.status_code)
print(r.text)