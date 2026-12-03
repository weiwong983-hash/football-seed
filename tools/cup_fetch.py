#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 ESPN 公开 scoreboard 接口的杯赛历史比分，整理成 train-cups 能吃的 CSV。

用法：
  python3 cup_fetch.py --slug uefa.champions --div UCL --out data/cups/ucl.csv \
                       --start 2023-09-01 --end 2026-12-02

只用公开接口：https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard?dates=YYYYMMDD
不登录、不带 key、不绕验证。
"""

import argparse
import concurrent.futures
import csv
import datetime
import json
import random
import sys
import time
import urllib.error
import urllib.request

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer/%s/scoreboard?dates=%s"
UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
FIELDS = ["Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR",
          "HomeXG", "AwayXG", "Stage", "Leg", "Neutral"]
DELAY = 0.4


def fetch_day(slug, day):
    url = BASE % (slug, day.strftime("%Y%m%d"))
    for attempt in range(4):
        try:
            time.sleep(random.uniform(0, DELAY * 2))
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # 并发打太猛会被临时挡（403），退避后再试
            if exc.code in (403, 429):
                time.sleep(6 + attempt * 5)
                continue
            return None
        except Exception:
            if attempt == 3:
                return None
            time.sleep(1.0 + attempt)
    return None


def score_of(comp):
    raw = comp.get("score")
    if isinstance(raw, dict):
        raw = raw.get("value", raw.get("displayValue"))
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--slug", required=True)
    ap.add_argument("--div", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--weekdays", default="",
                    help="只扫这些星期几（0=周一 … 6=周日，逗号分隔）；留空扫全部")
    args = ap.parse_args(argv)

    start = datetime.date.fromisoformat(args.start)
    end = datetime.date.fromisoformat(args.end)
    days = [start + datetime.timedelta(days=i) for i in range((end - start).days + 1)]
    if args.weekdays:
        allowed = {int(item) for item in args.weekdays.split(",") if item.strip()}
        days = [d for d in days if d.weekday() in allowed]
        print("按星期过滤 %s，保留 %d 天" % (args.weekdays, len(days)))
    print("扫描 %d 天：%s ~ %s（并发 %d）" % (len(days), start, end, args.workers))

    payloads = {}
    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(fetch_day, args.slug, d): d for d in days}
        for fut in concurrent.futures.as_completed(futures):
            d = futures[fut]
            payloads[d] = fut.result()
            done += 1
            if done % 200 == 0:
                print("  进度 %d/%d" % (done, len(days)))

    failed = sum(1 for v in payloads.values() if v is None)
    rows, seen = [], set()
    for d in sorted(payloads):
        data = payloads[d]
        if not data:
            continue
        for event in data.get("events") or []:
            comp = (event.get("competitions") or [{}])[0]
            if (comp.get("status") or {}).get("type", {}).get("state") != "post":
                continue
            eid = event.get("id")
            if eid in seen:
                continue
            competitors = {t.get("homeAway"): t for t in comp.get("competitors") or []}
            home_t, away_t = competitors.get("home"), competitors.get("away")
            if not home_t or not away_t:
                continue
            hg, ag = score_of(home_t), score_of(away_t)
            if hg is None or ag is None:
                continue
            seen.add(eid)
            stage = ((event.get("season") or {}).get("slug") or "").replace("-", " ")
            rows.append({
                "Div": args.div,
                "Date": event["date"][:10],
                "HomeTeam": home_t["team"]["displayName"],
                "AwayTeam": away_t["team"]["displayName"],
                "FTHG": hg,
                "FTAG": ag,
                "FTR": "H" if hg > ag else ("A" if ag > hg else "D"),
                "HomeXG": "",
                "AwayXG": "",
                "Stage": stage,
                "Leg": "",
                "Neutral": "1" if "final" in stage else "0",
            })

    rows.sort(key=lambda r: (r["Date"], r["HomeTeam"]))
    with open(args.out, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    teams = {r["HomeTeam"] for r in rows} | {r["AwayTeam"] for r in rows}
    print("-" * 52)
    print("完场比赛 %d 场 → %s" % (len(rows), args.out))
    print("球队 %d 支｜日期 %s ~ %s｜失败日 %d/%d" %
          (len(teams), rows[0]["Date"] if rows else "-", rows[-1]["Date"] if rows else "-",
           failed, len(days)))
    if rows:
        per_season = {}
        for r in rows:
            y = r["Date"][:4] if r["Date"][5:7] >= "07" else str(int(r["Date"][:4]) - 1)
            per_season[y] = per_season.get(y, 0) + 1
        print("按赛季：" + "；".join("%s/%s %d 场" % (y, str(int(y) + 1)[2:], n)
                                    for y, n in sorted(per_season.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
