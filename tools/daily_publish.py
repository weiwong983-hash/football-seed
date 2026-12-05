#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日数据发布闸门：质检通过才把种子与简报推到仓库。

分工：抓取侧只跑 refresh.py --dry / football-brief.py --dry（只在本地产出），
推送统一走这里——先按《足球质检规则细则 v1》+ 口径补充 v1.1 质检，
trusted 才 commit & push，否则原样列出问题退回。

用法：
  python3 tools/daily_publish.py                 # 质检 + 通过即推送
  python3 tools/daily_publish.py --no-push       # 走完全流程但不推（演练）
  python3 tools/daily_publish.py --seed <path> --brief-dir <dir>

退出码：0 已推送或无需推送 / 1 质检不过（未推） / 2 前置失败（未推）
"""
import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys

CST = dt.timezone(dt.timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = "/home/user/Doubao/chats/38458211502321410/repo"
DEFAULT_SEED = "/home/user/football-seed/lineup_seed.json"
DEFAULT_AVAIL = "/home/user/football-predictor/data/availability.json"
DEFAULT_BRIEF = "/home/user/football-predictor/data/briefs"
ENV_FILE = "/home/user/football-seed/.env"


def log(msg):
    print("[publish] %s" % msg, flush=True)


def token():
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(key):
            return os.environ[key]
    for line in open(ENV_FILE, encoding="utf-8"):
        if line.startswith("GITHUB_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def git(repo, *args, check=True):
    cmd = ["git", "-C", repo] + list(args)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("git %s 失败：%s" % (" ".join(args), (r.stderr or r.stdout).strip()[:300]))
    return r.stdout.strip()


def main():
    ap = argparse.ArgumentParser(description="每日数据发布闸门")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--seed", default=DEFAULT_SEED)
    ap.add_argument("--avail", default=DEFAULT_AVAIL)
    ap.add_argument("--brief-dir", default=DEFAULT_BRIEF)
    ap.add_argument("--no-push", action="store_true", help="演练：不推送")
    a = ap.parse_args()

    tok = token()
    today = dt.datetime.now(CST).strftime("%Y-%m-%d")

    # 1) 同步仓库，拿到「远端上一版」
    remote = "https://x-access-token:%s@github.com/weiwong983-hash/football-seed.git" % tok
    git(a.repo, "fetch", "-q", remote, "main")
    # 远端被别人推过就先变基，否则最后 push 必然 non-fast-forward 被拒
    if git(a.repo, "rev-parse", "HEAD") != git(a.repo, "rev-parse", "FETCH_HEAD"):
        rb = subprocess.run(["git", "-C", a.repo, "rebase", "-q", "FETCH_HEAD"], capture_output=True, text=True)
        if rb.returncode != 0:
            subprocess.run(["git", "-C", a.repo, "rebase", "--abort"], capture_output=True, text=True)
            log("本地有未推送提交且与远端冲突，变基已回滚，需人工合并（多半是 handoff.md）")
            return 2
        log("已变基到远端最新（%s）" % git(a.repo, "rev-parse", "HEAD")[:7])
    head_before = git(a.repo, "rev-parse", "HEAD")
    prev_path = os.path.join(a.repo, ".prev_seed.json")
    open(prev_path, "w", encoding="utf-8").write(git(a.repo, "show", "HEAD:lineup_seed.json"))
    log("远端上一版已取出（HEAD %s）" % head_before[:7])

    # 2) 质检
    out_dir = os.path.join(a.repo, ".qc_run")
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    qc = os.path.join(HERE, "qc_v1.py")
    cmd = [sys.executable, qc, "--seed", a.seed, "--prev", prev_path, "--avail", a.avail,
           "--brief", a.brief_dir, "--remote", os.path.join(a.repo, "lineup_seed.json"), "--out", out_dir]
    r = subprocess.run(cmd, capture_output=True, text=True)
    print(r.stdout.strip())
    if r.returncode == 2:
        log("P0 前置闸门未过，不推")
        return 2
    rep = json.load(open(os.path.join(out_dir, "qc_report.json"), encoding="utf-8"))
    ver = rep["seedVersion"]
    same = open(a.seed, "rb").read() == open(os.path.join(a.repo, "lineup_seed.json"), "rb").read()
    if rep["trust"] != "trusted":
        log("质检未过（trust=%s），不推。问题 %d 条，见上方明细。" % (rep["trust"], rep["summary"]["issueCount"]))
        return 1
    log("质检通过：seed v%s，8 条全过" % ver)

    if a.no_push:
        log("演练模式：质检通过（seed v%s），未入库、未推送，工作区保持干净" % ver)
        return 0

    # 3) 入库：种子 + 报告（简报不再入库）
    changed = []
    if not same:
        shutil.copy2(a.seed, os.path.join(a.repo, "lineup_seed.json"))
        changed.append("lineup_seed.json")
    os.makedirs(os.path.join(a.repo, "qc"), exist_ok=True)
    for src_name, dst_name in (("qc_report.json", "qc_report_%s.json" % ver),
                               ("qc_summary.md", "qc_summary_%s.md" % ver)):
        shutil.copy2(os.path.join(out_dir, src_name), os.path.join(a.repo, "qc", dst_name))
        changed.append("qc/%s" % dst_name)
    # 简报入库：当日简报 + latest.md。新鲜度闸：简报生成时间不得早于本版种子，
    # 防止把旧种子算出来的过期简报推上去（与 qc R8 同一口径）。
    briefs_dir = os.path.join(a.repo, "briefs")
    os.makedirs(briefs_dir, exist_ok=True)
    seed_ts = 0
    try:
        seed_meta = json.load(open(a.seed, encoding="utf-8"))
        upd = (seed_meta.get("updatedAt") or "")[:19]
        seed_ts = dt.datetime.strptime(upd, "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except (ValueError, OSError, json.JSONDecodeError):
        seed_ts = 0

    def _fresh(path):
        return os.path.exists(path) and os.path.getmtime(path) >= seed_ts

    pushed_briefs = []
    for src in (os.path.join(a.brief_dir, today + ".md"),
                os.path.join(a.brief_dir, "latest.md")):
        if _fresh(src):
            dst = os.path.join(briefs_dir, os.path.basename(src))
            shutil.copy2(src, dst)
            pushed_briefs.append("briefs/%s" % os.path.basename(src))
    if pushed_briefs:
        changed.extend(pushed_briefs)
        log("简报已入库：%s" % ", ".join(pushed_briefs))
    else:
        log("无新鲜简报可入库（当日简报与 latest.md 均缺失或早于本版种子）")

    if not changed:
        log("远端已是同一版（种子与简报均无变化），无需推送")
        return 0
    # 4) 提交推送 + handoff
    hp = os.path.join(a.repo, "handoff.md")
    entry = ("### %s 发布闸门（质检通过自动推送）\n\n"
             "- 质检 seed `v%s`：P0 三闸 + R1~R8 全过，trust=trusted\n"
             "- 入库：%s\n"
             "- 报告：`qc/qc_report_%s.json`\n\n") % (dt.datetime.now(CST).strftime("%H:%M"), ver, ", ".join(changed), ver)
    s = open(hp, encoding="utf-8").read()
    marker = "## %s\n\n" % today
    s = s.replace(marker, marker + entry, 1) if marker in s else ("## %s\n\n" % today) + entry + s
    open(hp, "w", encoding="utf-8").write(s)
    git(a.repo, "add", "-A")
    git(a.repo, "-c", "user.name=weiwong983-hash", "-c", "user.email=weiwong983-hash@users.noreply.github.com",
        "commit", "-q", "-m", "seed v%s 质检通过推送（%s）" % (ver, ", ".join(changed[:3])))
    push = subprocess.run(["git", "-C", a.repo, "push", "-q", remote, "main"], capture_output=True, text=True)
    if push.returncode != 0:
        err = (push.stderr or push.stdout).strip()
        # 一轮自愈：抓完变基再推一次
        git(a.repo, "fetch", "-q", remote, "main", check=False)
        rb = subprocess.run(["git", "-C", a.repo, "rebase", "-q", "FETCH_HEAD"], capture_output=True, text=True)
        if rb.returncode == 0:
            push = subprocess.run(["git", "-C", a.repo, "push", "-q", remote, "main"], capture_output=True, text=True)
        if push.returncode != 0:
            subprocess.run(["git", "-C", a.repo, "rebase", "--abort"], capture_output=True, text=True)
            log("推送失败：%s" % err[:300])
            return 2
    log("已推送：%s（commit %s）" % (", ".join(changed), git(a.repo, "rev-parse", "HEAD")[:7]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
