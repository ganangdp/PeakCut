"""Campaign payment terms persist without currency conversion or changing legacy USD defaults."""
import os, sys, tempfile
os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-pay-")
os.environ.update(DATABASE_URL="", PEAKCUT_VERIFY_EMAIL="0", PEAKCUT_ACCOUNTS="1")
sys.path.insert(0, ".")
from fastapi.testclient import TestClient
from studio import auth, creators, db, posting, server
from unittest.mock import patch

db.init()
owner, _ = auth._create("owner@example.com", "owner", password_hash="x")
BASE = "https://clips.example.com"
client = TestClient(server.app, base_url=BASE, headers={"Origin": BASE})
client.cookies.set(auth.COOKIE, auth.start_session(owner.id))
URL = "/api/my-campaigns"

def add(data):
    r = client.post(URL, json=data)
    assert r.status_code == 200, r.text
    return r.json()["campaign"]

assert creators._campaign({"name": "Old", "rate": 2.5})["rate_views"] == 1000
usd = add({"name": "USD", "rate": 2.5})
idr = add({"name": "Rupiah", "rate": "12000", "currency": "IDR", "rate_views": "4000"})
assert (usd["rate"], usd["currency"], usd["rate_views"]) == (2.5, "USD", 1000)
assert (idr["rate"], idr["currency"], idr["rate_views"]) == (12000, "IDR", 4000)
r = client.put(f"{URL}/{idr['key']}", json={"brief": "#verified"})
assert r.status_code == 200 and r.json()["campaign"]["rate_views"] == 4000
for bad in ({"rate_views": 0}, {"rate_views": 2.5}, {"rate_views": 1_000_000_001}, {"currency": "XXX"}, {"rate": "NaN"}):
    assert client.put(f"{URL}/{idr['key']}", json=bad).status_code == 400
creators._lib_mem.clear()
r = client.get(URL)
assert r.status_code == 200 and '"rate_views":4000' in r.text and '"currency":"IDR"' in r.text
c = dict(creators.DEFAULTS, id="creator", name="Tester")
js = [{"id": tag, "creator": "creator", "clips": [], "campaign": e["key"]} for tag,e in [("r",idr),("u",usd)]]
ps = [{"job": tag, "creator": "creator", "views": n, "status": "posted", "posted_at": 1, "due_at": 1}
      for tag,n in [("r",8000),("u",1000),("other",50)]]
with patch.object(posting, "_mine", return_value=ps), patch.object(creators, "all_creators", return_value=[c]), patch.object(creators, "lib_all", return_value=[idr,usd]), patch.object(posting.jobs, "list_jobs", return_value=js):
    r = client.get("/api/overview")
    assert r.status_code == 200 and r.json()["creators"][0]["earnings_by_currency"] == {"IDR": 24000, "USD": 2.5}
print("PASS campaign pay round-trip, legacy defaults, validation and separate estimates")
