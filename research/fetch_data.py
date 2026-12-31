#!/usr/bin/env python3
"""Download 15-minute Hyperliquid candles for the Tidewatch perp universe."""
import argparse
import csv
import json
import os
import time
import urllib.request

COINS = ["ZEC", "HYPE", "NEAR", "BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AAVE", "UNI"]
URL = "https://api.hyperliquid.xyz/info"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data")
    ap.add_argument("--days", type=int, default=10)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    now_ms = int(time.time() * 1000)
    for coin in COINS:
        body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": "15m",
                "startTime": now_ms - args.days * 86400000, "endTime": now_ms}}
        req = urllib.request.Request(URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "tidewatch-crypto/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            rows = json.loads(resp.read())
        path = os.path.join(args.out, f"hl_{coin}_15m.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["t", "o", "h", "l", "c", "v", "n"])
            for x in rows:
                w.writerow([x["t"], x["o"], x["h"], x["l"], x["c"], x["v"], x["n"]])
        print(coin, len(rows), path)


if __name__ == "__main__":
    main()
