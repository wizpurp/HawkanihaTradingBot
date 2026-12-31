import os
import requests
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["TRADIER_SANDBOX_TOKEN"]
ACCOUNT = os.environ["TRADIER_SANDBOX_ACCOUNT"]

r = requests.get(
    f"https://sandbox.tradier.com/v1/accounts/{ACCOUNT}/positions",
    headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json"
    }
)

print(r.status_code)
print(r.text)