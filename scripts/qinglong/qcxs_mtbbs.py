# -*- coding: utf-8 -*-
"""
MT 论坛 青龙自动助手（多账号）

功能：Cookie 缓存、概率签到、新消息提醒、时段通知。

站点现状：MT 论坛前置阿里云 ESA，未过挑战时返回 200 + 几 KB 挑战页
（`<html><script>var arg1='<40位hex>'...`），页面 JS 用 arg1 算出
`acw_sc__v2` 写回 Cookie 后 reload。Discuz 的 HTML 结构没变，所以
旧脚本拿到的不是论坛页，签到/登录随之失败。

本脚本按 App 端（Flutter 客户端）同一套思路处理：

- **结构判定**拦截页（不认厂商特征），任何"不是一个能用的论坛页"都命中；
- **用本次挑战响应里的 arg1 计算** `acw_sc__v2`（不能拿浏览器里复制来的，
  它与浏览器那一轮的 arg1 绑定，配不上当前的 acw_tc）；
- 挑战响应的 `Set-Cookie` 带 `acw_tc` / `cdn_sec_tc`，Session 自动收下，
  再由脚本补上 `acw_sc__v2`（三者缺一不可）；
- 解完**原样重放本次请求**，最多重试 `CHALLENGE_MAX_SOLVES` 次；
- Cookie 缓存包含 acw 三件套（同一 Session / 同一账号内配对，跨账号不共享）。

算法（置乱表 + 固定 key 异或）与站点的 acw_sc__v2 算法一致；站点若改算法，
日志会出现「没有 arg1」或「连续 N 次未能通过」，届时需更新 `acw_sc_v2()`。
"""

import json
import math
import os
import random
import re
import time
from datetime import datetime

import requests

# ===================== 站点与请求配置 =====================
HOST = "bbs.binmt.cc"
BASE_URL = "https://" + HOST

LOGIN_PAGE_URL = BASE_URL + "/member.php?mod=logging&action=login&mobile=2"
CHECK_PROFILE_URL = BASE_URL + "/home.php?mod=space&do=profile"
SIGN_PAGE_URL = BASE_URL + "/k_misign-sign.html"
SIGN_API_URL = BASE_URL + "/plugin.php?id=k_misign:sign&operation=qiandao"

# 与 App 的「浏览模式」默认一致：移动 UA 决定克米移动模板
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; SM-G973F) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/116.0.0.0 Mobile Safari/537.36"
)

INVALID_KEYWORDS = ["登录后更精彩", "请先登录"]
CACHE_DIR = "cache"

# ===================== 人机验证（acw_sc__v2）配置 =====================
# 一次请求最多自解并重放几次；超过即判定"站点算法可能已变"
CHALLENGE_MAX_SOLVES = 3
# 拦截页体积上限（真实 Discuz 页面远大于此，挑战页通常几 KB）
INTERSTITIAL_MAX_BYTES = 64 * 1024

# 固定异或 key（40 位 hex，跨站点/跨时间不变）
ACW_XOR_KEY = "3000176000856006061501533003690027800375"
# 位置置乱表（unsbox 步骤用；1-based，长度 40）
ACW_PERM = (
    15, 35, 29, 24, 33, 16, 1, 38, 10, 9,
    19, 31, 40, 27, 22, 23, 25, 13, 6, 11,
    39, 18, 20, 8, 14, 21, 32, 26, 2, 30,
    7, 4, 17, 5, 3, 28, 34, 37, 12, 36,
)
ACW_ARG1_RE = re.compile(r"""arg1\s*=\s*['"]([0-9A-Fa-f]{40})['"]""")
# 论坛页骨架痕迹：任一命中即认为"这是论坛页"，不是拦截页
DISCUZ_SKELETON_RE = re.compile(r"""id\s*=\s*["']?(ct|hd|ft|postlist|thread_subject)\b""")

# ===================== 全局日志变量 =====================
log = ""


class ChallengeError(Exception):
    """站点人机验证无法自解（算法变更 / 交互式验证）。"""


# ===================== 统一日志函数 =====================
def printlog(msg):
    global log
    print(msg)
    log += msg + "\n"


# ===================== 工具函数 =====================
def parse_time_range(env_val):
    if not env_val:
        return []
    ranges = []
    for part in env_val.split(","):
        part = part.strip()
        if "-" not in part:
            continue
        try:
            s, e = map(int, part.split("-", 1))
            ranges.append((s, e))
        except ValueError:
            continue
    return ranges


def is_in_time(ranges):
    h = datetime.now().hour
    return any(s <= h <= e for s, e in ranges)


def get_sign_probability(sign_ranges):
    if not sign_ranges:
        return 0.0

    h = datetime.now().hour
    current_range = None
    for s, e in sign_ranges:
        if s <= h <= e:
            current_range = (s, e)
            break
    if not current_range:
        return 0.0

    s_h, e_h = current_range
    total_hours = e_h - s_h
    if total_hours <= 0:
        return 100.0

    passed = h - s_h
    x = passed / total_hours

    # 标准指数上升：前期慢 → 后期暴增
    prob = 100.0 * (math.exp(3 * x) - 1) / (math.exp(3) - 1)

    if h == e_h:
        prob = 100.0

    return round(prob, 2)


def send_one_notify(username):
    global log
    # 从日志里提取关键状态
    status = []
    if "Cookie已过期" in log:
        status.append("Cookie无效")
    if "异常" in log:
        status.append("!异常!")
    if "签到成功" in log:
        status.append("签到成功")
    elif "签到失败" in log:
        status.append("签到失败")

    m = re.search(r"新消息：(\d+) 条", log)
    if m:
        status.append("有%s条消息" % m.group(1))

    # 没有重要消息，不发送
    if not status:
        print("没有重要消息，不发送通知。")
        return

    title = "[MT论坛] %s | %s" % (username, " ".join(status))

    try:
        notify_res = QLAPI.systemNotify({"title": title, "content": log.strip()})
        if notify_res.get("code") == 200:
            print("通知发送成功")
    except Exception:
        print("\n===== 通知标题 =====")
        print(title)
        print("===== 完整日志 =====")
        print(log.strip())


# ===================== 缓存操作 =====================
def init_cache(username):
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(CACHE_DIR, "%s.json" % username)
    default = {"cookie": "", "sign_date": ""}
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data, cache_file
        except Exception:
            return default, cache_file
    return default, cache_file


def save_cache(cache_file, cookie=None, sign_date=None):
    data = {}
    if os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    if cookie is not None:
        data["cookie"] = cookie
    if sign_date is not None:
        data["sign_date"] = sign_date
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ===================== 人机验证：acw_sc__v2 自解 =====================
def extract_acw_arg1(body):
    """从挑战页正文提取 arg1；不是挑战页则返回 None。"""
    m = ACW_ARG1_RE.search(body or "")
    return m.group(1) if m else None


def acw_sc_v2(arg1):
    """由 arg1 计算 acw_sc__v2（与挑战页 JS 等价）。

    ① unsbox：按 ACW_PERM 把 arg1 重新排位；
    ② hexXor：与 ACW_XOR_KEY 按字节异或，结果补足两位 hex。
    """
    q = [""] * len(ACW_PERM)
    for i, ch in enumerate(arg1):
        for z, p in enumerate(ACW_PERM):
            if p == i + 1:
                q[z] = ch
    u = "".join(q)
    out = []
    limit = min(len(u), len(ACW_XOR_KEY))
    for x in range(0, limit - 1, 2):
        out.append("%02x" % (int(u[x:x + 2], 16) ^ int(ACW_XOR_KEY[x:x + 2], 16)))
    return "".join(out)


def _has_discuz_skeleton(lower_body):
    if "discuz" in lower_body or "formhash" in lower_body or "comiis" in lower_body:
        return True
    return bool(DISCUZ_SKELETON_RE.search(lower_body))


def _visible_text_len(html):
    text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]*>", " ", text)
    return len(" ".join(text.split()))


def looks_like_interstitial(resp):
    """判断响应是否"不是一个能用的论坛页"——通用拦截页（人机验证 / WAF）。

    刻意不做厂商特征匹配，只看结构：真实 Discuz 页面必然有 <body> 且带论坛骨架；
    挑战页通常无 <body> 且只有脚本。宁可判成论坛页（漏判只是回到"结构可能已变"），
    也不要把正常页误判成拦截页。
    """
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" not in ctype:
        return False
    body = resp.text or ""
    if not body or len(body) > INTERSTITIAL_MAX_BYTES:
        return False
    lower = body.lower()
    if "<html" not in lower:
        return False
    if "<body" in lower:
        if _has_discuz_skeleton(lower):
            return False
        return _visible_text_len(body) < 256
    return "<script" in lower or "<meta" in lower


def solve_challenge(session, resp):
    """用本次挑战响应的 arg1 算 acw_sc__v2 并写入 Session；解不出返回 False。

    `acw_tc` / `cdn_sec_tc` 已由 Session 从同一响应的 Set-Cookie 收下，
    这里只补第三件；三者必须来自**同一轮**，所以存在缓存里的 token
    只在本账号自己的 Session 里复用，不与其它账号共享。
    """
    arg1 = extract_acw_arg1(resp.text)
    if not arg1:
        printlog("命中站点拦截页，但页面里没有 arg1（可能是新型/交互式验证），无法自解")
        return False
    token = acw_sc_v2(arg1)
    session.cookies.set("acw_sc__v2", token, domain=HOST, path="/")
    printlog("人机验证已自解：acw_sc__v2=%s...（依据本轮 arg1）" % token[:8])
    return True


def new_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Referer": BASE_URL + "/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    return session


def mt_request(session, method, url, **kwargs):
    """所有论坛请求的唯一出口：命中拦截页则自解后原样重放。

    重放是安全的——响应是挑战页说明请求根本没到论坛应用层。
    """
    kwargs.setdefault("timeout", 15)
    for attempt in range(CHALLENGE_MAX_SOLVES + 1):
        resp = session.request(method, url, **kwargs)
        if not looks_like_interstitial(resp):
            return resp
        if attempt >= CHALLENGE_MAX_SOLVES:
            raise ChallengeError("站点人机验证连续 %d 次未能通过（算法可能已变）"
                                 % CHALLENGE_MAX_SOLVES)
        printlog("检测到站点拦截页（%d 字节），尝试本地自解..." % len(resp.text))
        if not solve_challenge(session, resp):
            # 不可自解：原样返回，由调用方按业务语义判断（通常是登录页/过期）
            return resp
        time.sleep(0.5 + random.uniform(0, 0.5))

    raise ChallengeError("请求重试次数异常")


# ===================== Cookie 加载 / 保存 =====================
def load_cookie_into_session(session, cookie_str):
    if not cookie_str:
        return
    for item in cookie_str.split(";"):
        item = item.strip()
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        # acw_sc__v2 与 acw_tc 是同轮配对，缓存在同一文件里，直接复用；
        # 过期后首个请求会再被挑战，届时自动重解。
        session.cookies.set(k, v, domain=HOST, path="/")


def cookie_string(session):
    pairs = []
    seen = set()
    for c in session.cookies:
        if c.name in seen:
            continue
        seen.add(c.name)
        pairs.append("%s=%s" % (c.name, c.value))
    return "; ".join(pairs)


# ===================== 登录 =====================
# 克米模板错误提示：<div class="comiis_password_top">...<p class="f_c">消息</p></div>
# （与 App 的 checkPageError 同一结构；登录失败、验证码闸门都走这里）
COMIIS_MSG_RE = re.compile(
    r'<div class="comiis_password_top">[\s\S]*?<p class="f_c">([\s\S]*?)</p>'
)
DISCUZ_MSG_RE = re.compile(r'<div id="messagetext">[\s\S]*?<p>([\s\S]*?)</p>')


def parse_login_result(html):
    """判读登录 POST 的响应：ok / captcha / error + 可直接展示的文案。

    站点在**连续登录失败**后会改成"先过图形验证码再校验密码"
    （`请输入验证码后继续登录` + `member.php?...&auth=` 令牌 + `misc.php?mod=seccode` 图片）。
    这种情况不是密码错，必须单独报出来，否则只会误导成"账号密码错误"。
    """
    if "欢迎您回来" in html or "欢迎" in html:
        return "ok", ""

    m = COMIIS_MSG_RE.search(html) or DISCUZ_MSG_RE.search(html)
    msg = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
    msg = re.sub(r"\s+", " ", msg)

    if "验证码" in msg or ("auth=" in html and "验证码" in html):
        return "captcha", msg or "请输入验证码后继续登录"
    if msg:
        return "error", msg
    return "error", "响应结构未知（%d 字节）" % len(html)


def login(session, username, password):
    """登录。返回 "ok" / "captcha"（本次跳过） / "fail"。

    区分 "captcha" 是为了让调用方直接跳过本次运行——那不是密码问题，
    站点通常在十几分钟后自行解除（失败计数按来源 IP 计）。
    """
    printlog("正在登录：%s" % username)
    try:
        resp = mt_request(session, "GET", LOGIN_PAGE_URL)

        lh_match = re.search(r"loginhash=([A-Za-z0-9]+)\">", resp.text)
        if not lh_match:
            printlog("未获取到 loginhash")
            return "fail"
        loginhash = lh_match.group(1)

        fh_match = re.search(r"id=\"formhash\" value='([a-f0-9]{8})'", resp.text)
        if not fh_match:
            printlog("未获取到 formhash")
            return "fail"
        formhash = fh_match.group(1)

        login_submit_url = (
            BASE_URL + "/member.php?mod=logging&action=login"
            "&loginsubmit=yes&loginhash=%s&mobile=2" % loginhash
        )

        data = {
            "formhash": formhash,
            "referer": BASE_URL + "/forum.php?mobile=2",
            "loginfield": "username",
            "username": username,
            "password": password,
            "questionid": "0",
            "answer": "",
        }

        resp = mt_request(session, "POST", login_submit_url, data=data)
        verdict, detail = parse_login_result(resp.text)
        if verdict == "ok":
            printlog("登录成功")
            return "ok"
        if verdict == "captcha":
            printlog("登录被图形验证码拦截：%s" % detail)
            return "captcha"
        printlog("登录失败：%s" % detail)
        return "fail"
    except ChallengeError as e:
        printlog("登录被人机验证拦截：%s" % e)
        return "fail"
    except Exception as e:
        printlog("登录异常：%s" % e)
        return "fail"


# ===================== 签到 =====================
def do_sign(session):
    printlog("开始签到")
    try:
        resp = mt_request(session, "GET", SIGN_PAGE_URL)
        formhash = (
            re.search(r"formhash=([a-f0-9]{8})", resp.text)
            or re.search(r"name=\"formhash\" value=\"([a-f0-9]{8})\"", resp.text)
        )
        if not formhash:
            return False, "未获取 formhash"

        sign_url = "%s&formhash=%s&format=empty&inajax=1" % (SIGN_API_URL, formhash.group(1))
        resp = mt_request(
            session,
            "POST",
            sign_url,
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

        txt = resp.text
        if "今日已签" in txt or "重复签到" in txt:
            # 该账号已在别处签到，直接判定为签到成功
            return True, "签到成功"
        if "成功" in txt or "获得" in txt:
            return True, "签到成功"
        return False, "签到返回：%s" % txt[:80]
    except ChallengeError as e:
        return False, "人机验证未通过：%s" % e
    except Exception as e:
        return False, "签到发生异常：%s" % e


# ===================== 检查 Cookie + 消息 =====================
def check_cookie_and_message(session):
    try:
        resp = mt_request(session, "GET", CHECK_PROFILE_URL, allow_redirects=True)
        if resp.status_code in (301, 302):
            return False, 0
        for kw in INVALID_KEYWORDS:
            if kw in resp.text:
                return False, 0
        match = re.search(r'<span class="sidenv_num bg_del f_f">(\d+)</span>', resp.text)
        msg_count = int(match.group(1)) if match else 0
        return True, msg_count
    except ChallengeError as e:
        # 验证过不去不等于 Cookie 过期，不要清 Cookie，但要让人知道（触发通知）
        printlog("检查页面被人机验证拦截（异常）：%s" % e)
        return True, 0
    except Exception as e:
        # 出现异常不认为 Cookie 过期
        printlog("检查失败：%s" % e)
        return True, 0


# ===================== 单账号流程 =====================
def process_one_account(account, msg_ranges, sign_ranges):
    global log
    log = ""  # 每个账号清空日志

    username = account.get("username", "").strip()
    password = account.get("password", "").strip()

    printlog("========================================")
    printlog("账号：%s" % username)
    printlog("========================================")

    # 1. 检查账号密码
    if not username or not password:
        printlog("账号密码不完整")
        if is_in_time(msg_ranges):
            send_one_notify(username)
        return

    # 缓存
    cache_data, cache_file = init_cache(username)
    cached_cookie = cache_data.get("cookie", "").strip()
    last_sign_date = cache_data.get("sign_date", "")
    today = datetime.now().strftime("%Y-%m-%d")

    session = new_session()

    # 2. 有 Cookie 直接用，无则登录
    if cached_cookie:
        printlog("使用缓存Cookie")
        load_cookie_into_session(session, cached_cookie)
    else:
        printlog("无Cookie，执行登录")
        result = login(session, username, password)
        if result == "captcha":
            # 图形验证码是站点按 IP 计的临时闸门，过一会儿通常自行解除；
            # 本次直接跳过，不重试、不发通知（下次运行再试即可）。
            printlog("本次跳过：站点要求图形验证码，等下次运行再试")
            return
        if result != "ok":
            if is_in_time(msg_ranges):
                send_one_notify(username)
            return
        save_cache(cache_file, cookie=cookie_string(session))

    # 3. 签到逻辑
    if last_sign_date == today:
        printlog("今日已签到，跳过签到流程")
    else:
        prob = get_sign_probability(sign_ranges)
        printlog("当前签到概率：%s%%" % prob)
        if prob > 0 and random.uniform(0, 100) <= prob:
            sign_ok, sign_msg = do_sign(session)
            if sign_ok:
                printlog("%s" % sign_msg)
                save_cache(cache_file, sign_date=today)
            else:
                printlog("%s" % sign_msg)
        else:
            printlog("本次未触发签到")

    # 4. 最后检查 Cookie + 消息
    printlog("\n检查Cookie与消息")
    cookie_valid, msg_count = check_cookie_and_message(session)
    if not cookie_valid:
        printlog("Cookie已过期，已清空")
        save_cache(cache_file, cookie="")
    else:
        if msg_count > 0:
            printlog("新消息：%s 条" % msg_count)
        else:
            printlog("无新消息")
        # 回存一次：本轮可能刷新了 acw 三件套，下次运行可直接复用
        fresh = cookie_string(session)
        if fresh:
            save_cache(cache_file, cookie=fresh)

    if is_in_time(msg_ranges):
        send_one_notify(username)
    else:
        printlog("当前不在消息提醒时间段内，不发送通知")


# ===================== 环境变量配置 =====================
CONFIG_ENV = "mtbbs_config"
CONFIG_EXAMPLE = (
    '{"accounts":[{"username":"账号1","password":"密码1"}],'
    '"sign_time":"0-23","message_time":"8-12,18-22"}'
)


def load_config():
    """读取并校验 `mtbbs_config`：一个 JSON 对象装下全部配置。"""
    raw = os.getenv(CONFIG_ENV, "").strip()
    if not raw:
        print("请配置环境变量 %s，示例：\n%s" % (CONFIG_ENV, CONFIG_EXAMPLE))
        raise SystemExit(1)

    try:
        config = json.loads(raw)
    except ValueError as e:
        print("%s 不是合法 JSON：%s" % (CONFIG_ENV, e))
        raise SystemExit(1)

    if not isinstance(config, dict):
        print("%s 必须是 JSON 对象（形如 %s）" % (CONFIG_ENV, CONFIG_EXAMPLE))
        raise SystemExit(1)

    accounts = config.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        print("accounts 必须是非空数组，元素形如 {\"username\":\"...\",\"password\":\"...\"}")
        raise SystemExit(1)
    for i, acc in enumerate(accounts):
        if not isinstance(acc, dict):
            print("accounts[%d] 不是对象，应为 {\"username\":\"...\",\"password\":\"...\"}" % i)
            raise SystemExit(1)

    return {
        "accounts": accounts,
        # 时段均为「开始小时-结束小时」，多段用逗号分隔；缺省 = 不签到 / 不通知
        "sign_time": str(config.get("sign_time") or "").strip(),
        "message_time": str(config.get("message_time") or "").strip(),
    }


# ===================== 主入口 =====================
def main():
    print("=" * 60)
    print("     MT论坛 多账号自动助手（含人机验证自解）")
    print("=" * 60)

    config = load_config()
    accounts = config["accounts"]
    msg_ranges = parse_time_range(config["message_time"])
    sign_ranges = parse_time_range(config["sign_time"])

    total = len(accounts)
    print("共加载 %d 个账号" % total)
    print("签到时段：%s" % (config["sign_time"] or "未配置（不自动签到）"))
    print("通知时段：%s" % (config["message_time"] or "未配置（不发送通知）"))

    for i, acc in enumerate(accounts):
        process_one_account(acc, msg_ranges, sign_ranges)
        if i != total - 1:
            print("\n等待2秒")
            time.sleep(2)

    print("\n全部执行完成")


if __name__ == "__main__":
    main()
