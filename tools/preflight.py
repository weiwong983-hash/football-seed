#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包前硬闸（preflight）——放在仓库 tools/ 下，双方共用同一份。

任一项不过：禁止打包 / 禁止出包。退出码非 0 即为不放行。

用法：
  打包前   python tools/preflight.py --project <安卓工程根>
  出包前   python tools/preflight.py --project <安卓工程根> --stage post [--apk <apk>]

校验项：
  C1 版本成对    versionCode +1 且 versionName 尾号 +1（在 BUILD_LOG 台账基准之上）；
                 versionCode-尾号 的差值由基准动态推算（同段内成立），尾号进位到新段
                 （5.13.999→5.14.0）时自动放开差值校验，只认两者各自 +1
  C2 随包种子    assets/lineup_seed.json 的 version 必须等于远端仓库最新，同版本内容指纹一致
                 （远端优先走 GitHub contents API，避开 raw 的 CDN 缓存，刚推完也能读到）
  C3 种子完整性  队数 = 73，文件 > 10KB，JSON 可解析（防 548 字节样例回流）
  C4 签名        release 证书 CN=Football Predictor；post 阶段对产物验签，拒 Android Debug
  C5 产物 SHA256 post 阶段打印，供 handoff 抄写
  C6 数据文件    三个数据文件存在、非零且达到体积下限（防导出残缺）

退出码：0 全过｜1 有项不过（禁止打包/出包）｜2 输入不可达（同样禁止）
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))
REMOTE_REPO = "weiwong983-hash/football-seed"
REMOTE_RAW = "https://raw.githubusercontent.com/" + REMOTE_REPO + "/main/lineup_seed.json"
REMOTE_API = "https://api.github.com/repos/" + REMOTE_REPO + "/contents/lineup_seed.json?ref=main"
SEED_TEAMS = 73
SEED_MIN_BYTES = 10 * 1024
# 版本差值不再写死：实际由台账基准动态推算（base_code - base_patch），
# 这样尾号从 .999 进位到下一段 .0 时依然成立。下面只是 5.13.167/261 的参考值。
VERSION_OFFSET_REF = 94
TOOL_VERSION = "preflight 1.2 (2026-12-03)"
# 数据文件连同体积下限，防止导出器写出空壳（只判非零挡不住 1KB 的残缺文件）
DATA_FILES = [
    ("matches_export.csv", 1 * 1024 * 1024),
    ("model_export.json", 512 * 1024),
    ("xg_profile.json", 100 * 1024),
]
DEFAULT_PROJECT = os.path.join(os.path.expanduser("~"), "Doubao_bak", "chats", "2026-11-02", "football-android")


# ---------------------------------------------------------------- 工具

def read_text(path):
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        return fh.read()


def parse_gradle(text):
    code = re.search(r"versionCode\s*=\s*(\d+)", text)
    name = re.search(r'versionName\s*=\s*"([^"]+)"', text)
    return (int(code.group(1)) if code else None, name.group(1) if name else None)


def patch_of(version_name):
    m = re.search(r"(\d+)\s*$", version_name or "")
    return int(m.group(1)) if m else None


def next_name(version_name):
    """台账基准的下一版名称，供「未 bump」提示用；尾号到 999 时进位到下一段 .0。"""
    patch = patch_of(version_name)
    seg = version_name.rsplit(".", 1)[0]
    if patch is None:
        return version_name + ".1"
    if patch >= 999:
        parts = seg.split(".")
        if len(parts) >= 2 and parts[-1].isdigit():
            return "%s.%d.0" % (".".join(parts[:-1]), int(parts[-1]) + 1)
    return "%s.%d" % (seg, patch + 1)


def ledger_last(text):
    """BUILD_LOG 台账表最后一行（最新一条）。"""
    found = None
    for line in text.splitlines():
        m = re.match(r"^\|\s*(\d+\.\d+\.\d+)\s*\|\s*(\d+)\s*\|", line.strip())
        if m:
            found = (m.group(1), int(m.group(2)))
    return found


def sem_sha(seed):
    payload = {
        "items": sorted(
            [{"team": it.get("team"), "attack": it.get("attack"),
             "defence": it.get("defence"), "note": it.get("note")}
             for it in seed.get("items") or []],
            key=lambda x: str(x["team"])),
        "meta": seed.get("meta"),
        "note": seed.get("note"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _token():
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()


def _fetch_api():
    """GitHub contents API：不经过 raw 的 CDN 缓存层，刚推完也能立刻读到新版本。

    raw.githubusercontent.com 的 X-Cache 会命中旧对象，且带随机 query 也照样 HIT，
    所以拿它当首选会在"刚推种子马上打包"时误判。API 返回的是当次 blob 正文。

    匿名调 API 只有 60 次/小时，共享出口 IP 早就打满（实测直接 403），
    所以没 token 时不浪费这一跳，直接交给后面的通道。
    """
    token = _token()
    if not token:
        raise RuntimeError("未注入 GITHUB_TOKEN/GH_TOKEN，API 匿名限额 60 次/时不可靠，跳过")
    headers = {"User-Agent": "football-preflight/1.0",
               "Accept": "application/vnd.github.v3+json",
               "Authorization": "token " + token}
    req = urllib.request.Request(REMOTE_API, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        hint = "（token 无效/过期）" if exc.code in (401, 403) else ""
        raise RuntimeError("contents API HTTP %d%s" % (exc.code, hint))
    if data.get("encoding") != "base64" or not data.get("content"):
        raise RuntimeError("contents API 返回格式异常")
    seed = json.loads(base64.b64decode(data["content"]).decode("utf-8"))
    seed["_api_sha"] = (data.get("sha") or "")[:7]
    return seed


def _fetch_urllib():
    stamp = str(int(datetime.now().timestamp()))
    headers = {"User-Agent": "football-preflight/1.0"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "token " + token
    req = urllib.request.Request(REMOTE_RAW + "?t=" + stamp, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_powershell():
    """Windows 上 python/curl 可能不被本地代理的根证书信任，退回系统信任链。"""
    import tempfile
    tmp = os.path.join(tempfile.gettempdir(), "preflight_remote_seed.json")
    cmd = ("$ProgressPreference='SilentlyContinue';"
           "Invoke-WebRequest -Uri '%s' -UseBasicParsing -TimeoutSec 25 -OutFile '%s'" % (REMOTE_RAW, tmp))
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        raise RuntimeError("powershell 不存在")
    code, out = run_cmd([powershell, "-NoProfile", "-NonInteractive", "-Command", cmd], timeout=45)
    if code != 0 or not os.path.exists(tmp):
        raise RuntimeError("powershell 拉取失败: %s" % out.strip()[:120])
    with open(tmp, "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


def _fetch_gh():
    """本机 python/urllib 直连被代理拦时，用已登录的 gh 走 API（Accept: raw 直接返回文件正文）。"""
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("gh 不存在")
    code, out = run_cmd([gh, "api", "repos/%s/contents/lineup_seed.json" % REMOTE_REPO,
                         "-H", "Accept: application/vnd.github.raw"], timeout=45)
    if code != 0:
        raise RuntimeError("gh api 失败: %s" % out.strip()[:120])
    return json.loads(out)


def fetch_remote():
    errors = []
    order = (("api", _fetch_api), ("gh", _fetch_gh),
             ("raw", _fetch_urllib), ("powershell", _fetch_powershell))
    for attempt in range(2):
        for label, fn in order:
            try:
                data = fn()
                if isinstance(data, dict):
                    data["_source"] = label
                return data
            except Exception as exc:  # noqa: BLE001
                errors.append("%s#%d: %s: %s" % (label, attempt + 1, type(exc).__name__, str(exc)[:80]))
        if attempt == 0:
            time.sleep(3)
    raise RuntimeError("; ".join(errors[-3:]))


def find_apksigner():
    bases = [os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"), r"C:\Android"]
    for base in [b for b in bases if b and os.path.isdir(b)]:
        bt = os.path.join(base, "build-tools")
        if not os.path.isdir(bt):
            continue
        for ver in sorted(os.listdir(bt), reverse=True):
            for name in ("apksigner.bat", "apksigner"):
                path = os.path.join(bt, ver, name)
                if os.path.exists(path):
                    return path
    return None


def run_cmd(args, timeout=60):
    try:
        out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             timeout=timeout, check=False)
        return out.returncode, out.stdout.decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 127, "%s: %s" % (type(exc).__name__, exc)


def newest_apk(project):
    dist = os.path.join(project, "dist")
    if not os.path.isdir(dist):
        return None
    cands = [os.path.join(dist, f) for f in os.listdir(dist) if f.lower().endswith(".apk")]
    if not cands:
        return None
    return max(cands, key=os.path.getmtime)


class Result(object):
    def __init__(self):
        self.items = []
        self.failed = 0
        self.waiting = 0
        self.unknown = 0

    def add(self, cid, name, status, detail, expected="", actual=""):
        self.items.append({"id": cid, "name": name, "status": status,
                           "detail": detail, "expected": expected, "actual": actual})
        if status == "FAIL":
            self.failed += 1
        elif status == "WAIT":
            self.waiting += 1
        elif status == "UNKNOWN":
            self.unknown += 1

    def ok(self, cid, name, detail, expected="", actual=""):
        self.add(cid, name, "PASS", detail, expected, actual)

    def fail(self, cid, name, detail, expected="", actual=""):
        self.add(cid, name, "FAIL", detail, expected, actual)


# ---------------------------------------------------------------- 六项校验

def ledger_baseline(project):
    """版本基准：优先 BUILD_LOG.md 最后一行；没有台账就退回 dist 里最新 apk 的版本号。"""
    ledger_path = os.path.join(project, "BUILD_LOG.md")
    if os.path.exists(ledger_path):
        base = ledger_last(read_text(ledger_path))
        if base:
            return base, "台账"
    apk = newest_apk(project)
    if apk:
        m = re.search(r"v(\d+)\.(\d+)\.(\d+)", os.path.basename(apk))
        if m:
            patch = int(m.group(3))
            return ("%s.%s.%d" % (m.group(1), m.group(2), patch), patch + VERSION_OFFSET_REF), "dist 产物"
    return None, "无"


def c1_version(project, res):
    gradle_path = os.path.join(project, "app", "build.gradle.kts")
    if not os.path.exists(gradle_path):
        res.add("C1", "版本成对", "UNKNOWN", "缺 app/build.gradle.kts",
                "可读版本号", "缺失")
        return
    code, name = parse_gradle(read_text(gradle_path))
    base, base_src = ledger_baseline(project)
    if code is None or name is None or base is None:
        res.fail("C1", "版本成对", "无法解析版本号或版本基准（台账与 dist 均无）",
                 "versionCode/versionName/基准可用", "解析失败")
        return
    base_name, base_code = base
    patch = patch_of(name)
    base_patch = patch_of(base_name)
    if patch is None or base_patch is None:
        res.fail("C1", "版本成对", "versionName 尾号无法解析", "如 5.13.167", name)
        return

    base_seg = base_name.rsplit(".", 1)[0]
    new_seg = name.rsplit(".", 1)[0]
    seg_roll = (new_seg != base_seg and patch == 0)  # 如 5.13.999 -> 5.14.0

    dcode = code - base_code
    dpatch = 1 if seg_roll else patch - base_patch
    summary = "%d/%s（基准 %d/%s，来自%s）" % (code, name, base_code, base_name, base_src)

    if dcode == 0 and dpatch == 0:
        res.fail("C1", "版本成对", "未 bump：与台账最新一行完全相同",
                 "%d/%s" % (base_code + 1, next_name(base_name)), summary)
        return
    if dcode == 1 and dpatch == 0:
        res.fail("C1", "版本成对", "只改了 versionCode，versionName 尾号未动",
                 "两者同时 +1", summary)
        return
    if dcode == 0 and dpatch == 1:
        res.fail("C1", "版本成对", "只改了 versionName，versionCode 未动",
                 "两者同时 +1", summary)
        return
    if dcode != 1 or dpatch != 1:
        res.fail("C1", "版本成对", "相对台账不是各 +1（疑似双方各改一次）",
                 "各 +1", summary)
        return
    if new_seg == base_seg:
        dyn_offset = base_code - base_patch
        if code - patch != dyn_offset:
            res.fail("C1", "版本成对", "versionCode 与 versionName 尾号不成对",
                     "差值 %d（基准 %d - %d）" % (dyn_offset, base_code, base_patch),
                     "差值 %d" % (code - patch))
            return
        offset_note = "差值 %d（动态基准）" % dyn_offset
    else:
        offset_note = "段进位 %s→%s，差值校验已放开" % (base_seg, new_seg)
    res.ok("C1", "版本成对", summary + " " + offset_note,
           "%d/%s" % (code, name), summary)


def c2_seed_match(seed_path, seed, res):
    lv = seed.get("version")
    remote, err = None, None
    for attempt in range(3):
        try:
            remote = fetch_remote()
        except Exception as exc:  # noqa: BLE001
            err, remote = exc, None
        if remote is None:
            if attempt < 2:
                time.sleep(10)
                continue
            break
        rv = remote.get("version")
        if rv == lv:
            break
        # 随包比远端新：多半是远端还没刷到刚推的那版，再等一轮（raw 的 CDN 约 1 分钟）
        if isinstance(lv, int) and isinstance(rv, int) and lv > rv and attempt < 2:
            time.sleep(20)
            remote = None
            continue
        break
    if remote is None:
        res.fail("C2", "随包种子=远端", "远端不可达，无法确认随包是不是线上那份",
                 "可读取远端 lineup_seed.json", "%s" % err)
        return None
    lv, rv = seed.get("version"), remote.get("version")
    src = remote.get("_source", "?")
    blob = remote.get("_api_sha")
    src_note = "来源 %s%s" % (src, "，blob " + blob if blob else "")
    if lv != rv:
        if isinstance(lv, int) and isinstance(rv, int) and lv > rv:
            res.fail("C2", "随包种子=远端",
                     "随包 %s 比远端读到的 %s 新（%s，已重试 3 次）：刚推过种子多为缓存未刷新，"
                     "稍后重跑；长期如此说明远端确实没这版" % (lv, rv, src_note),
                     str(rv), str(lv))
        else:
            res.fail("C2", "随包种子=远端", "随包版本落后于远端（%s）" % src_note,
                     str(rv), str(lv))
        return remote
    if sem_sha(seed) != sem_sha(remote):
        res.fail("C2", "随包种子=远端", "版本号相同但内容指纹不同（疑似手改或旧样例改名）",
                 "同版本内容一致", "指纹不一致")
        return remote
    res.ok("C2", "随包种子=远端", "version %s，内容指纹一致，远端 %d 队（%s）" %
           (lv, len(remote.get("items") or []), src_note),
           str(rv), str(lv))
    return remote


def c3_seed_shape(seed_path, seed, res):
    size = os.path.getsize(seed_path) if os.path.exists(seed_path) else 0
    items = seed.get("items") or []
    n = len(items)
    problems = []
    if n != SEED_TEAMS:
        problems.append("队数 %d != %d" % (n, SEED_TEAMS))
    if size < SEED_MIN_BYTES:
        problems.append("文件 %d B < %d B（疑似示例数据）" % (size, SEED_MIN_BYTES))
    if problems:
        res.fail("C3", "种子完整性", "；".join(problems), "%d 队且 >%dKB" % (SEED_TEAMS, SEED_MIN_BYTES // 1024),
                 "%d 队 / %d B" % (n, size))
        return
    res.ok("C3", "种子完整性", "%d 队 / %d B" % (n, size), "%d 队且 >10KB" % SEED_TEAMS,
           "%d 队 / %d B" % (n, size))


def keystore_dn(project, password):
    ks = os.path.join(project, "football-release.keystore")
    if not os.path.exists(ks):
        return None, "缺 football-release.keystore"
    code, out = run_cmd(["keytool", "-J-Duser.language=en", "-list", "-v", "-keystore", ks,
                         "-storepass", password, "-alias", "football"])
    if code != 0:
        return None, "keytool 读取失败（口令错误或证书不可读）"
    m = re.search(r"CN=([^,\r\n]+)", out)
    if m:
        return "CN=" + m.group(1).strip(), ""
    return None, "未解析到证书主体（Owner/CN）"


def c4_signature_pre(project, res):
    gradle_path = os.path.join(project, "app", "build.gradle.kts")
    text = read_text(gradle_path) if os.path.exists(gradle_path) else ""
    missing = []
    for token, label in (('storeFile = rootProject.file("football-release.keystore")', "storeFile 指向 football-release.keystore"),
                         ('keyAlias = "football"', "keyAlias = football"),
                         ('System.getenv("FB_STORE_PASS")', "口令走 FB_STORE_PASS 环境变量"),
                         ("signingConfig = signingConfigs.getByName(\"release\")", "release 使用该签名配置")):
        if token not in text:
            missing.append(label)
    if missing:
        res.fail("C4", "签名", "build.gradle.kts 签名配置不完整：" + "；".join(missing),
                 "release 签名配置齐全", "缺项")
        return
    password = os.environ.get("FB_STORE_PASS", "").strip()
    if not password:
        res.fail("C4", "签名", "环境变量 FB_STORE_PASS 未注入，无法签名也无法验证证书",
                 "FB_STORE_PASS 已注入", "未设置")
        return
    cn, err = keystore_dn(project, password)
    if err:
        res.fail("C4", "签名", err, "CN=Football Predictor", "读取失败")
        return
    if "Football Predictor" not in cn:
        res.fail("C4", "签名", "证书主体不是 release 证书", "CN=Football Predictor", cn)
        return
    res.ok("C4", "签名", "CN=%s（release，别名 football）" % cn.split(",")[0].replace("CN=", "").strip(),
           "CN=Football Predictor", cn)


def c4_signature_post(apk, res):
    if not apk or not os.path.exists(apk):
        res.fail("C4", "签名", "产物不存在，无法验签", "dist 下有 apk", "缺失")
        return False
    signer = find_apksigner()
    if signer:
        code, out = run_cmd([signer, "verify", "--print-certs", apk])
        certs = re.findall(r"certificate DN:\s*(.+)", out)
        if code != 0 or not certs:
            res.fail("C4", "签名", "apksigner 验签失败", "签名有效", out.strip()[:160])
            return False
        dn = certs[0].strip()
    else:
        code, out = run_cmd(["keytool", "-J-Duser.language=en", "-printcert", "-jarfile", apk])
        m = re.search(r"CN=([^,\r\n]+)", out)
        if code != 0 or not m:
            res.fail("C4", "签名", "验签工具不可用且 keytool 读取失败", "签名有效", "无法验签")
            return False
        dn = "CN=" + m.group(1).strip()
    if "Android Debug" in dn or "Football Predictor" not in dn:
        res.fail("C4", "签名", "产物签名不是 release 证书", "CN=Football Predictor", dn)
        return False
    res.ok("C4", "签名", "产物已验签：" + dn.split(",")[0], "CN=Football Predictor", dn)
    return True


def c5_sha256(apk, res, stage):
    if stage != "post":
        res.add("C5", "产物 SHA256", "WAIT", "待打包后执行 --stage post", "SHA256 已打印", "未执行")
        return
    if not apk or not os.path.exists(apk):
        res.fail("C5", "产物 SHA256", "产物不存在", "dist 下有 apk", "缺失")
        return
    h = hashlib.sha256()
    with open(apk, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    res.ok("C5", "产物 SHA256", "%s  %d B" % (h.hexdigest().upper(), os.path.getsize(apk)),
           "64 位十六进制", h.hexdigest().upper())


def human_size(n):
    """体积按量级选单位，避免残缺文件被打成 0.00MB 看不出差多少。"""
    if n < 1024 * 1024:
        return "%.0fKB" % (n / 1024.0)
    return "%.2fMB" % (n / 1048576.0)


def c6_data_files(project, res):
    assets = os.path.join(project, "app", "src", "main", "assets")
    detail, bad = [], []
    for name, floor in DATA_FILES:
        path = os.path.join(assets, name)
        if not os.path.exists(path):
            bad.append("%s 缺失" % name)
            detail.append("%s=缺失" % name)
            continue
        size = os.path.getsize(path)
        detail.append("%s=%s" % (name, human_size(size)))
        if size <= 0:
            bad.append("%s 体积为 0" % name)
        elif size < floor:
            bad.append("%s %s 低于下限 %s（疑似导出残缺）" % (name, human_size(size), human_size(floor)))
    if bad:
        res.fail("C6", "数据文件", "；".join(bad), "三项均存在且达到体积下限", "；".join(detail))
        return
    res.ok("C6", "数据文件", "；".join(detail), "三项均存在且达到体积下限", "；".join(detail))


# ---------------------------------------------------------------- 主流程

def main(argv=None):
    ap = argparse.ArgumentParser(description="打包前硬闸")
    ap.add_argument("--project", default=os.environ.get("FOOTBALL_PROJECT") or DEFAULT_PROJECT)
    ap.add_argument("--seed", default=None)
    ap.add_argument("--apk", default=None)
    ap.add_argument("--stage", choices=["pre", "post", "all"], default="all")
    args = ap.parse_args(argv)

    project = os.path.abspath(args.project)
    seed_path = args.seed or os.path.join(project, "app", "src", "main", "assets", "lineup_seed.json")
    if not os.path.isdir(project):
        print("工程目录不存在：%s" % project)
        print("用 --project 指定安卓工程根（含 app/build.gradle.kts 与 BUILD_LOG.md）")
        return 2
    if not os.path.exists(seed_path):
        print("随包种子不存在：%s" % seed_path)
        return 2
    try:
        seed = json.loads(read_text(seed_path))
    except Exception as exc:  # noqa: BLE001
        print("随包种子无法解析：%s" % exc)
        return 1

    stage = args.stage
    apk = args.apk or newest_apk(project)
    res = Result()

    c1_version(project, res)
    remote = c2_seed_match(seed_path, seed, res)
    c3_seed_shape(seed_path, seed, res)
    if stage == "post":
        c4_signature_post(apk, res)
    else:
        c4_signature_pre(project, res)
    c5_sha256(apk, res, stage)
    c6_data_files(project, res)

    now = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    print("=" * 66)
    print(" football 打包前硬闸 %s   stage=%s" % (TOOL_VERSION, stage))
    print(" project : %s" % project)
    print(" seed    : %s" % seed_path)
    print(" apk     : %s" % (apk or "(待生成)"))
    print(" time    : %s CST" % now)
    print("=" * 66)
    for item in res.items:
        mark = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WAIT": "[WAIT]", "UNKNOWN": "[????]"}[item["status"]]
        print("%s %-4s %-12s %s" % (mark, item["id"], item["name"], item["detail"]))
    print("-" * 66)

    if res.failed:
        verdict = "禁止打包" if stage != "post" else "禁止出包"
        print("结论: %s（%d 项未过）" % (verdict, res.failed))
    elif res.waiting:
        print("结论: 打包前校验通过（C5 待出包后执行 --stage post）")
    elif res.unknown:
        print("结论: 无法判定（%d 项缺少输入，按未过处理）" % res.unknown)
    else:
        print("结论: 通过（六项全过）")

    payload = {
        "stage": stage,
        "result": "fail" if res.failed else ("unknown" if res.unknown else "pass"),
        "checks": res.items,
        "version": {"file": parse_gradle(read_text(os.path.join(project, "app", "build.gradle.kts")))
                    if os.path.exists(os.path.join(project, "app", "build.gradle.kts")) else None},
        "seed": {"path": seed_path, "version": seed.get("version"),
                 "items": len(seed.get("items") or []),
                 "bytes": os.path.getsize(seed_path)},
        "remote": {"version": (remote or {}).get("version"),
                   "items": len((remote or {}).get("items") or [])},
        "apk": {"path": apk, "sha256": next((i["actual"] for i in res.items if i["id"] == "C5" and i["status"] == "PASS"), None)},
    }
    print("PREFLIGHT_JSON " + json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0 if (not res.failed and not res.unknown) else 1


if __name__ == "__main__":
    sys.exit(main())




