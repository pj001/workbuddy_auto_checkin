#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_signin.py —— 在你自己的电脑上用浏览器登录 WorkBuddy，导出一份「长期可用」的登录态。

为什么不用 refresh_token.py 那条路拿 refresh token：
    桌面端的登录态是它自己的。你把它导出来存进 Secret，桌面端下次启动会自己续期
    并换一个新的 refresh token —— 旧的那个当场作废（一次性令牌，消费即销毁）。
    于是导出的那份很快就变成废的。这就是「refresh_token 又失效了」的真正原因，
    不是过期，是被桌面端轮换掉了。

这条路拿的是**插件自己的登录态**（官方插件 @magpie-community/opencode-workbuddy-auth
用的同一条链路），桌面端管不着它：
    1. POST /v2/plugin/auth/state?platform=workbuddy  → state + 登录页地址
    2. 浏览器里完成登录（扫码 / 账号密码）
    3. GET  /v2/plugin/auth/token?state=<state>       → accessToken + refreshToken
    4. GET  /v2/plugin/login/account?state=<state>    → uid / 企业信息（只作标识）

寿命：access token 约 28 天、refresh token 约 30 天。但**每次续期 WorkBuddy 都会
开一个全新的 30 天窗口**，所以只要一个月内续一次、并把新的一对存回去，这个登录态
就不会死 —— 这就是 wb_auto.py 里自动续期那套东西的意义。

用法：
    python wb_signin.py                          # 浏览器登录，打印 session + 手动配置指引
    python wb_signin.py --gh-repo OWNER/REPO      # 有 gh CLI 时直接写入 Secret
    python wb_signin.py --gh-repo OWNER/REPO --secret-name WB_SESSION_2
                                                  # 多账号：第 N 个账号用 WB_SESSION_N

安全约定：
  - 明文 token 只出现在本进程内存与最终那一次目标位置；
  - 命令行参数、环境变量、日志均不含明文 token；
  - 不写临时 token 文件。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ENDPOINT = "https://copilot.tencent.com"
PLATFORM = "workbuddy"
# 桌面端版本号：登录页据此决定显示哪些登录方式（官方插件同款）
CLIENT_VERSION = "5.9.3"
REQUEST_TIMEOUT = 15
SIGN_IN_TOTAL = 5 * 60     # 最多等 5 分钟登录
POLL_INTERVAL = 1.0
# 登录还没完成时 WorkBuddy 给的码：继续等，不当失败
PENDING_CODES = (11217,)
# 账号信息还没准备好时给的码
ACCOUNT_PENDING_CODES = (12151,)


def log(msg):
    print(msg, flush=True)


def request(url, headers, method="GET", payload=None):
    """一次 HTTP 请求。返回 (status, body)；网络异常时 status 为 -1。"""
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, {"msg": raw[:200]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"msg": raw[:200]}
    except Exception as e:
        return -1, {"msg": "%s: %s" % (type(e).__name__, e)}


def begin_signin(endpoint):
    """第一步：换一对 state 与登录页地址。"""
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy/" + CLIENT_VERSION,
        "X-No-Authorization": "true",
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
        "X-No-Department-Info": "true",
    }
    code, body = request(endpoint + "/v2/plugin/auth/state?platform=" + PLATFORM,
                         headers, method="POST", payload={})
    bcode = body.get("code") if isinstance(body, dict) else None
    if code != 200 or bcode not in (0, None):
        raise SystemExit("发起登录失败（HTTP %s，code %s）：%s"
                         % (code, bcode, (body or {}).get("msg")))
    data = body.get("data") or {}
    state = data.get("state")
    auth_url = data.get("authUrl")
    if not state or not auth_url:
        raise SystemExit("WorkBuddy 没有给出登录页地址")
    # 登录页要带桌面端版本号与随机会话号，官方插件就是这么拼的
    parts = urllib.parse.urlsplit(auth_url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
         if k not in ("version", "loginSessionId")]
    q.append(("version", CLIENT_VERSION))
    q.append(("loginSessionId", os.urandom(16).hex()))
    url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))
    return state, url


def wait_for_token(endpoint, state, url, open_browser=True):
    """第二步：轮询到登录完成，拿到 access / refresh。"""
    query = urllib.parse.quote(state, safe="")
    headers = {"Accept": "application/json", "User-Agent": "WorkBuddy/" + CLIENT_VERSION}

    log("")
    log("请在浏览器里完成 WorkBuddy 登录（最多等 %d 分钟）：" % (SIGN_IN_TOTAL // 60))
    log("  %s" % url)
    log("")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass  # 打不开就算了，上面的链接可以手动复制

    deadline = time.time() + SIGN_IN_TOTAL
    while True:
        code, body = request(endpoint + "/v2/plugin/auth/token?state=" + query, headers)
        bcode = body.get("code") if isinstance(body, dict) else None
        if code == 200 and bcode in (0, None):
            data = body.get("data") or {}
            if data.get("accessToken"):
                return data
        elif code not in (408, 429) and bcode not in PENDING_CODES:
            raise SystemExit("获取 token 失败（HTTP %s，code %s）：%s"
                             % (code, bcode, (body or {}).get("msg")))
        if time.time() > deadline:
            raise SystemExit("登录未在 %d 分钟内完成，请重试" % (SIGN_IN_TOTAL // 60))
        time.sleep(POLL_INTERVAL)


def fetch_account(endpoint, state, access, domain):
    """第三步：取账号信息（uid / 企业）。只作标识，不参与鉴权，失败不影响登录。"""
    query = urllib.parse.quote(state, safe="")
    headers = {
        "Accept": "application/json",
        "User-Agent": "WorkBuddy/" + CLIENT_VERSION,
        "Authorization": "Bearer " + access,
        "X-Domain": domain,
        "X-No-User-Id": "true",
        "X-No-Enterprise-Id": "true",
    }
    deadline = time.time() + 60
    while True:
        code, body = request(endpoint + "/v2/plugin/login/account?state=" + query, headers)
        bcode = body.get("code") if isinstance(body, dict) else None
        if code == 200 and bcode in (0, None):
            return body.get("data") or {}
        if bcode not in ACCOUNT_PENDING_CODES and code not in (408, 429):
            return {}
        if time.time() > deadline:
            return {}
        time.sleep(POLL_INTERVAL)


def build_session(endpoint, data, account):
    """把 WorkBuddy 给的 token 整理成一份 session。"""
    now = int(time.time() * 1000)
    access = data.get("accessToken") or ""
    refresh = data.get("refreshToken") or ""
    domain = data.get("domain") or urllib.parse.urlsplit(endpoint).netloc

    expires = as_int(data.get("expiresAt"))
    if expires <= 0:
        expires = now + as_int(data.get("expiresIn")) * 1000
    refresh_expires = as_int(data.get("refreshExpiresAt"))
    if refresh_expires <= 0:
        refresh_expires = now + as_int(data.get("refreshExpiresIn")) * 1000

    return {
        "access": access,
        "refresh": refresh,
        "expires": expires,
        "refreshExpires": refresh_expires,
        "domain": domain,
        "uid": (account or {}).get("uid") or "",
        "nickname": (account or {}).get("nickname") or "",
        "enterpriseId": (account or {}).get("enterpriseId") or "",
    }


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def fmt_time(ms):
    if not ms:
        return "未知"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


def access_secret_name(session_name):
    """登录态 Secret 名 -> 兼容用的 access token Secret 名。

    WB_SESSION    -> WB_ACCESS_TOKEN      （账号 1）
    WB_SESSION_2  -> WB_ACCESS_TOKEN_2    （账号 N）
    其它自定义名字返回 None：不猜后缀，避免写错槽位。
    """
    if session_name == "WB_SESSION":
        return "WB_ACCESS_TOKEN"
    prefix = "WB_SESSION_"
    if session_name.startswith(prefix) and session_name[len(prefix):].isdigit():
        return "WB_ACCESS_TOKEN_" + session_name[len(prefix):]
    return None


def save_secret(name, payload, repo):
    """写 GitHub Secret。明文只作为 stdin 传给 gh，不出现在命令行与进程列表里。"""
    if shutil.which("gh") is None:
        return False, "未检测到 GitHub CLI（gh）"
    proc = subprocess.run(
        ["gh", "secret", "set", name, "--repo", repo],
        input=payload.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        return False, proc.stderr.decode("utf-8", "replace").strip()
    return True, ""


def normalize_repo(value):
    repo = value.strip().rstrip("/")
    if repo.endswith(".git"):
        repo = repo[:-len(".git")]
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise SystemExit("仓库格式应为 OWNER/REPO（例如 FXmonkey/workbuddy_auto_checkin），收到：%s" % value)
    return repo


def main():
    ap = argparse.ArgumentParser(description="浏览器登录 WorkBuddy 并导出长期登录态")
    ap.add_argument("--gh-repo", help="OWNER/REPO；给了且本机有 gh 就直接写入 Secret")
    ap.add_argument("--secret-name", default="WB_SESSION",
                    help="登录态 Secret 名（默认 WB_SESSION；账号 2 用 WB_SESSION_2，"
                         "兼容项会自动对齐成 WB_ACCESS_TOKEN_2）")
    ap.add_argument("--endpoint", default=os.environ.get("WB_ENDPOINT") or DEFAULT_ENDPOINT)
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器，只打印链接")
    args = ap.parse_args()

    repo = normalize_repo(args.gh_repo) if args.gh_repo else None

    state, url = begin_signin(args.endpoint)
    data = wait_for_token(args.endpoint, state, url, open_browser=not args.no_browser)

    domain = data.get("domain") or urllib.parse.urlsplit(args.endpoint).netloc
    account = fetch_account(args.endpoint, state, data.get("accessToken") or "", domain)
    sess = build_session(args.endpoint, data, account)

    if not sess["refresh"]:
        raise SystemExit("WorkBuddy 没给 refresh token，这条登录态无法自动续期，请重试")

    log("")
    log("登录成功：%s（uid %s）" % (sess["nickname"] or "(未命名)", sess["uid"] or "-"))
    log("  access token  到期：%s" % fmt_time(sess["expires"]))
    log("  refresh token 到期：%s" % fmt_time(sess["refreshExpires"]))
    log("  domain：%s" % sess["domain"])

    payload = json.dumps(sess, ensure_ascii=False)
    written = []
    if repo:
        pairs = [(args.secret_name, payload)]
        # 兼容项必须跟着账号走：账号 2 写 WB_ACCESS_TOKEN_2，不能覆盖账号 1 的
        compat = access_secret_name(args.secret_name)
        if compat:
            pairs.append((compat, sess["access"]))
        for name, value in pairs:
            ok, why = save_secret(name, value, repo)
            if ok:
                written.append(name)
            else:
                log("写入 Secret %s 失败：%s" % (name, why))

    if written:
        log("")
        log("已写入 GitHub Secret（仓库 %s）：%s" % (repo, "、".join(written)))
        log("云端会在 access token 快到期时自动续期，并把新的一对写回 %s。" % args.secret_name)
        return 0

    log("")
    log("请手动配置：")
    log("  1) 复制下方两个标记之间的内容")
    if repo:
        log("  2) 打开 https://github.com/%s/settings/secrets/actions/new" % repo)
        log("  3) Name 填 %s，Secret 粘贴内容，保存" % args.secret_name)
        _compat = access_secret_name(args.secret_name)
        if _compat:
            log("  4) 另建一个 Name 为 %s 的 Secret，粘贴下方 access token（兼容旧流程）" % _compat)
    else:
        log("  2) GitHub Actions 版：Settings → Secrets and variables → Actions，新建 %s 并粘贴" % args.secret_name)
    log("")
    log("----- 以下为 session（整段 JSON） -----")
    log(payload)
    log("----- 以上为 session -----")
    log("")
    log("----- 以下为 access token（兼容旧流程） -----")
    log(sess["access"])
    log("----- 以上为 access token -----")
    log("")
    log("[安全提醒] token 等同登录态，请勿粘贴到聊天、日志或任何第三方站点。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
