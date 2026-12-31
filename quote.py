import os
import requests
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["TRADIER_LIVE_TOKEN"]

r = requests.get(
    "https://api.tradier.com/v1/markets/quotes",
    params={"symbols": "SPY"},
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json"
    }
)

print(r.status_code)
print(r.text)