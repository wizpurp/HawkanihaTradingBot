import json
import os
import requests
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["TRADIER_SANDBOX_TOKEN"]

with open("config.json", "r") as f:
    config = json.load(f)

OPTION = config["option_symbol"]

r = requests.get(
    "https://sandbox.tradier.com/v1/markets/quotes",
    params={"symbols": OPTION},
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json"
    }
)

print(r.status_code)
print(r.text)