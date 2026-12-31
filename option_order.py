import os
import requests
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["TRADIER_SANDBOX_TOKEN"]
ACCOUNT = os.environ["TRADIER_SANDBOX_ACCOUNT"]

data = {
    "class": "option",
    "symbol": "SPY",
    "option_symbol": "SPY260623C00520000",
    "side": "buy_to_open",
    "quantity": "1",
    "type": "market",
    "duration": "day"
}

r = requests.post(
    f"https://sandbox.tradier.com/v1/accounts/{ACCOUNT}/orders",
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json"
    },
    data=data
)

print(r.status_code)
print(r.text)