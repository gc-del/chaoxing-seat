# -*- coding: utf-8 -*-
"""超星图书馆定时抢座（全自动稳妥版）

模式:
  python main.py template       生成/重置 config.json
  python main.py manualcaptcha  人工弹窗点选测试（不涉及账号，推荐先跑这个验证闭环）
  python main.py captcha        自动识别离线测试（不涉及账号；对彩色艺术字识别率低）
  python main.py test           登录测试 + 座位页解析（登录一次，不触发预约）
  python main.py room           查询图书馆房间列表（需 dept_id_enc）
  python main.py dryrun         组装完整预约请求包（含验证码 validate，不发送）
  python main.py grab           定时抢座（凭 dry_run 开关决定是否真实提交）
  python main.py sign           今日签到（自动找待签到记录）
  python main.py signback       今日签退/退座（自动找使用中记录）
  python main.py loop           常驻模式：每天自动抢座，启动一次即可（无人值守）
"""
import json
import os
import random
import sys
import time
import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEBUG_DIR = BASE_DIR / "debug_median"
# 多账号支持：第二个 job 通过环境变量指定独立配置与独立标记（done_/done2_）
CONFIG_FILE = (os.environ.get("CONFIG_FILE") or "config.json").strip() or "config.json"
DONE_FLAG_PREFIX = (os.environ.get("DONE_FLAG_PREFIX") or "done").strip() or "done"

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, str(BASE_DIR))

import requests

from captcha_click import CaptchaError
from chaoxing import ChaoxingClient, ChaoxingError, OFFICE
from notify import notify as push_note

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ = datetime.timezone(datetime.timedelta(hours=8))


def now_cn():
    """当前北京时间（服务器/云主机时区可能是 UTC，必须显式指定）"""
    return datetime.datetime.now(TZ)


def today_cn():
    return now_cn().date()

LOG_FILE = None


def log(msg):
    line = f"[{now_cn().strftime('%H:%M:%S')}] {msg}"
    print(line)
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def beep(ok=True):
    try:
        import winsound
        seq = [(1000, 150), (1400, 150), (1800, 400)] if ok else [(500, 300)]
        for freq, dur in seq:
            winsound.Beep(freq, dur)
    except Exception:
        pass


WEEK_IDX = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6}

CONFIG_TEMPLATE = {
    "dry_run": True,
    "username": "学习通账号（手机号/学号）",
    "password": "学习通密码",
    "room_id": "",
    "seat_num": "",
    "start_time": "08:00",
    "end_time": "22:00",
    "grab_time": "07:00:00",
    "reserve_next_day": True,
    "days_of_week": [],
    "dept_id_enc": "",
    "use_dept_id_enc": True,
    "max_submit_attempts": 3,
    "seat_fallback": "near",
    "seat_fallback_count": 6,
    "captcha_mode": "ai",
    "ai_vision_provider": "deepseek",
    "ai_providers": "deepseek",
    "ai_samples": 3,
    "ai_max_rounds": 2,
    "ai_pre_rounds": 8,
    "ai_thinking": "disabled",
    "deepseek_api_key": "",
    "deepseek_model": "deepseek-flash",
    "glm_api_key": "",
    "glm_model": "glm-4v-flash",
    "qwen_api_key": "",
    "qwen_model": "qwen3-vl-plus",
    "doubao_api_key": "",
    "doubao_model": "doubao-seed-1-6-vision",
    "baidu_api_key": "",
    "baidu_secret_key": "",
    "gemini_api_key": "",
    "gemini_model": "gemini-2.5-flash",
    "gemini_proxy": "",
    "ai_image_scale": 3,
    "captcha_test_rounds": 3,
    "captcha_max_rounds": 6,
    "pre_brush_fails": 3,
    "loop_start_hour": 6,
    "loop_backfill": True,
    "login_lead_minutes": 10,
    "pre_brush_lead_minutes": 9,
    "notify_webhook": "",
    "salt": "",
}


def load_config():
    path = BASE_DIR / CONFIG_FILE
    if not path.exists():
        write_config_template()
        print("尚未创建 config.json，已为你生成模板并退出。请填写后重试。")
        print(f"路径: {path}")
        sys.exit(1)
    return json.loads(path.read_text(encoding="utf-8"))


def write_config_template():
    path = BASE_DIR / "config.json"
    path.write_text(json.dumps(CONFIG_TEMPLATE, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def init_debug_dir():
    DEBUG_DIR.mkdir(exist_ok=True)
    global LOG_FILE
    LOG_FILE = DEBUG_DIR / f"log_{now_cn().strftime('%Y%m%d_%H%M%S')}.txt"


def wait_to(target_ts):
    """分段睡眠到指定时刻，避免系统时改/长睡阻塞 Ctrl+C"""
    while True:
        remain = target_ts - time.time()
        if remain <= 0:
            return
        time.sleep(min(remain, 30))


def done_flag_path():
    """当日标记路径（第二账号用 DONE_FLAG_PREFIX=done2，与主账号互不干扰）"""
    return BASE_DIR / f"{DONE_FLAG_PREFIX}_{today_cn().isoformat()}.txt"


def write_done_flag(status, note=""):
    """写入今日完成标记（Actions 后续 run 读到即作废，避免重复消耗与重复提交）

    已存在标记时不覆盖：多个并发 run 竞争时，保留第一个写入的结果。
    """
    path = done_flag_path()
    if path.exists():
        return path
    try:
        path.write_text(f"{status} {note}".strip(), encoding="utf-8")
    except Exception:
        return None
    return path


def done_flag_exists():
    """今日是否已处理（成功或放弃）——用于 run 排队醒来后的二次检查"""
    return done_flag_path().exists()


SEAT_ISSUE_KEYWORDS = ("已被占", "已被预约", "已占用", "座位已满", "座位不存在",
                        "已被别人")
# 明确的时间问题（换座也没用）——注意"该时间段已被占用"是座位被占，不能靠"时间"二字一刀切排除
TIME_ISSUE_KEYWORDS = ("已过", "已结束", "未开始", "不在可预约", "不在预约")


def build_seat_candidates(cfg):
    """座位候选序列：目标座位优先，其后就近扩展（192 → 191/193 → 190/194 …）

    seat_fallback: "near"=就近扩展 / "none"=不换座 / "193,191"=自定义顺序
    seat_fallback_count: 就近扩展时前后各取几个（默认 6）
    """
    base = str(cfg.get("seat_num") or "").strip()
    if not base:
        return []
    mode = str(cfg.get("seat_fallback") or "near").strip()
    if mode.lower() in ("", "none", "off", "0"):
        return [base]
    if mode.lower() != "near":
        items = [s.strip() for s in mode.split(",") if s.strip()]
        return items if base in items else [base] + items
    try:
        n = int(base)
    except ValueError:
        return [base]
    span = int(cfg.get("seat_fallback_count") or 6)
    out = [base]
    for d in range(1, span + 1):
        if n - d > 0:
            out.append(str(n - d))
        out.append(str(n + d))
    return out


def is_seat_issue(msg):
    """服务端是否提示座位不可用（被占/不存在等）

    注意排除"时间段已过"这类时间问题——那不是座位问题，换座也没用。
    """
    if not msg:
        return False
    if any(k in msg for k in TIME_ISSUE_KEYWORDS):
        return False
    return any(k in msg for k in SEAT_ISSUE_KEYWORDS)


def next_target_datetime(cfg):
    grab_time = cfg["grab_time"]
    days = [d.lower().strip() for d in (cfg.get("days_of_week") or [])]
    for d in days:
        if d not in WEEK_IDX:
            raise ValueError(f"days_of_week 配置无效: {d}（应使用 Monday~Sunday 英文全称）")
    now = now_cn()
    for i in range(0, 8):
        date = now.date() + datetime.timedelta(days=i)
        if days and WEEK_IDX[date.strftime("%A").lower()] not in [WEEK_IDX[d] for d in days]:
            continue
        target = datetime.datetime.combine(date, datetime.time.fromisoformat(grab_time),
                                          tzinfo=TZ)
        if target > now:
            return target
    raise ValueError(f"未来 8 天内找不到包含 {days} 的放座时刻")


def make_solver(cfg, _log):
    """按 config.captcha_mode 选择求解器：
    ai=多模态大模型(Gglm/Gemini)识别+人工兜底 / manual=人工弹窗点选 / auto=ddddocr 自动识别"""
    mode = cfg.get("captcha_mode", "manual")
    if mode == "ai":
        from ai_captcha import AICaptchaSolver
        return AICaptchaSolver(cfg, log=_log)
    if mode == "baidu":
        from baidu_ocr import BaiduHybridSolver
        return BaiduHybridSolver(cfg.get("baidu_api_key"), cfg.get("baidu_secret_key"), log=_log)
    if mode == "manual":
        from manual_captcha import ManualCaptchaSolver
        return ManualCaptchaSolver(log=_log)
    from captcha_click import CaptchaSolver
    return CaptchaSolver(log=_log)


def cmd_captcha(cfg, _log):
    from captcha_click import CaptchaSolver, new_session
    rounds = int(cfg.get("captcha_test_rounds") or 3)
    solver = CaptchaSolver(log=_log)
    session = new_session()
    referer = f"{OFFICE}/front/third/apps/seat/select"
    ok = 0
    for i in range(1, rounds + 1):
        _log(f"----- 验证码测试第 {i}/{rounds} 轮 -----")
        try:
            validate = solver.solve(session, referer, max_rounds=3, save_dir=DEBUG_DIR)
            ok += 1
            _log(f"第 {i} 轮 validate = {validate}")
        except Exception as e:
            _log(f"第 {i} 轮失败: {e}")
    _log(f"成功率 {ok}/{rounds}。验证码图片与识别过程已保存到 {DEBUG_DIR}")
    return 0 if ok else 1


def cmd_manualcaptcha(cfg, _log):
    from captcha_click import new_session
    rounds = int(cfg.get("captcha_test_rounds") or 1)
    solver = make_solver(cfg, _log)
    solver.preload_models()
    session = new_session()
    referer = f"{OFFICE}/front/third/apps/seat/select"
    ok = 0
    for i in range(1, rounds + 1):
        _log(f"----- 验证码测试第 {i}/{rounds} 轮 -----")
        try:
            validate = solver.solve(session, referer, max_rounds=3, save_dir=DEBUG_DIR)
            ok += 1
            _log(f"第 {i} 轮 validate = {validate}")
        except Exception as e:
            _log(f"第 {i} 轮失败: {e}")
    _log(f"成功率 {ok}/{rounds}（captcha_mode={cfg.get('captcha_mode', 'manual')}，弹窗中点错会自动弹新题重来）")
    return 0 if ok else 1


def cmd_test(cfg, _log):
    if not cfg.get("username") or not cfg.get("password"):
        _log("config 中未填写账号密码，无法测试登录")
        return 1
    client = ChaoxingClient(cfg["username"], cfg["password"])
    _log("发起登录测试（仅验证账号，不触发任何预约）...")
    client.login()
    _log("[OK] 登录成功")
    offset = client.server_time_offset()
    if offset is not None:
        _log(f"本机与服务器时间相差约 {offset} 秒（超过 ±3 秒建议校时，会影响放座瞬间抢抓）")
    room_id = str(cfg.get("room_id") or "")
    seat_num = str(cfg.get("seat_num") or "")
    if room_id and seat_num:
        page = client.fetch_seat_page(room_id, seat_num)
        (DEBUG_DIR / "seat_page_last.html").write_text(page["html"], encoding="utf-8")
        _log(f"座位页获取[OK]: {page['url']}")
        _log(f"enc 盐值(submit_enc): {page['enc_salt']}（None 即提取失败，页面已保存到 debug_median/seat_page_last.html）")
        if page["dept_enc"]:
            _log(f"页面中发现 deptIdEnc: {page['dept_enc']}")
    else:
        _log("config 未填 room_id/seat_num，跳过座位页测试")
    return 0


def cmd_room(cfg, _log):
    if not cfg.get("username") or not cfg.get("password"):
        _log("config 中未填写账号密码")
        return 1
    client = ChaoxingClient(cfg["username"], cfg["password"])
    client.login()
    _log("[OK] 登录成功")
    rooms = client.room_list(cfg.get("dept_id_enc") or "")
    if not rooms:
        _log("房间列表为空：很可能缺少/填错 dept_id_enc。房间号备用获取法：")
        _log("在图书馆列表页断网 → 点某图书馆的'选座' → 复制出的网址里 id= 即房间号")
        return 1
    for r in rooms:
        path = " > ".join([r.get("firstLevelName", ""), r.get("secondLevelName", ""), r.get("thirdLevelName", "")])
        _log(f"roomId={r.get('id')}  {path}")
    return 0


def prepare_submit_package(client, cfg, solver, _log, day=None):
    """组装完整提交包：取座位页(拿 enc 盐值) → 刷验证码 → enc 签名。返回 (info, page)"""
    room_id = str(cfg["room_id"])
    seat_num = str(cfg["seat_num"])
    if day is None:
        day = today_cn()
        if cfg.get("reserve_next_day", True):
            day += datetime.timedelta(days=1)
        day = day.isoformat()
    page = client.fetch_seat_page(room_id, seat_num)
    if not page["enc_salt"]:
        (DEBUG_DIR / "seat_page_fail.html").write_text(page["html"], encoding="utf-8")
        raise ChaoxingError("座位页未能提取 submit_enc 盐值（HTML 已保存到 debug_median/seat_page_fail.html）")
    # 验证码 referer 固定用 select 页（与人工测试成功路径一致；seat/code referer 曾致校验失败）
    # 验证码必须用独立匿名会话：登录会话的 cookie 泄漏到验证码域会被风控判定拒绝（实测）
    from captcha_click import new_session
    validate = solver.solve(new_session(),
                            referer=f"{OFFICE}/front/third/apps/seat/select",
                            max_rounds=int(cfg.get("captcha_max_rounds") or 6),
                            save_dir=DEBUG_DIR, allow_manual=False)
    info = client.build_submit(
        room_id=room_id, seat_num=seat_num, day=day,
        start=cfg["start_time"], end=cfg["end_time"],
        captcha=validate, enc_salt=page["enc_salt"],
    )
    return info, page


def cmd_dryrun(cfg, _log):
    if not cfg.get("room_id") or not cfg.get("seat_num"):
        _log("config 需先填 room_id 与 seat_num")
        return 1
    if not cfg.get("username") or not cfg.get("password"):
        _log("config 中未填写账号密码")
        return 1
    solver = make_solver(cfg, _log)
    solver.preload_models()
    client = ChaoxingClient(cfg["username"], cfg["password"])
    client.login()
    _log("[OK] 登录成功，开始组装预约请求包（不会发送）...")
    info, page = prepare_submit_package(client, cfg, solver, _log)
    qs = "&".join(f"{k}={v}" for k, v in info.items())
    _log("----- 请求包（dry_run 模式，不会发出）-----")
    _log(f"URL: {OFFICE}/data/apps/seat/submit")
    _log(f"参数: {qs}")
    _log(f"day={info['day']} 时段={info['startTime']}-{info['endTime']} 座位={info['seatNum']} 房间={info['roomId']}")
    _log("[OK] dryrun 完成：请求参数可信后，把 config.json 的 dry_run 改为 false 即可实抢")
    return 0


def cmd_once(cfg, _log):
    """立即执行一次完整真实提交（协议验证 / 即时抢座）。显式调用，不受 dry_run 限制"""
    import json as _json
    for key in ("username", "password", "room_id", "seat_num", "start_time", "end_time"):
        if not cfg.get(key):
            _log(f"config 缺少必要字段: {key}")
            return 1
    solver = make_solver(cfg, _log)
    solver.preload_models()
    client = ChaoxingClient(cfg["username"], cfg["password"])
    client.login()
    _log("[OK] 登录成功")
    day = today_cn()
    if cfg.get("reserve_next_day", True):
        day += datetime.timedelta(days=1)
    info, page = prepare_submit_package(client, cfg, solver, _log, day=day.isoformat())
    _log(f"发出真实提交: day={info['day']} 座位={info['seatNum']} 房间={info['roomId']} "
         f"时段={info['startTime']}-{info['endTime']}")
    resp = client.submit(info)
    _log(f"服务端响应: {_json.dumps(resp, ensure_ascii=False)[:400]}")
    if resp.get("success"):
        beep(True)
        _log("[OK][OK][OK] 预约成功！请到图书馆确认。")
        push_note(cfg, "预约成功",
                  f"房间 {cfg['room_id']} 座位 {cfg['seat_num']} "
                  f"{cfg['start_time']}-{cfg['end_time']} 日期 {info['day']}")
        write_done_flag("ok", f"seat={cfg['seat_num']} {info['day']}")
        return 0
    beep(False)
    push_note(cfg, "预约未成功", f"服务端响应: {str(resp)[:120]}")
    # 手动补抢失败不写标记：不应影响当天的自动流程（否则自动流程会被误作废）
    return 1


def cmd_grab(cfg, _log):
    for key in ("username", "password", "room_id", "seat_num", "start_time", "end_time", "grab_time"):
        if not cfg.get(key):
            _log(f"config 缺少必要字段: {key}")
            return 1
    dry_run = bool(cfg.get("dry_run", True))
    if dry_run:
        _log("!!DRY_RUN 演练模式：不会发出任何预约请求，仅演练流程!!")
    max_attempts = int(cfg.get("max_submit_attempts") or 3)

    # 补抢模式：定时触发延迟到放座时刻之后，只要还没到"开始时段"就仍可预约当天时段，
    # 此时立即执行一次抢座（不等待 07:00）。
    # 手动触发（FORCE_IMMEDIATE=1）则无论几点都立即执行一次。
    now = now_cn()
    _log(f"时区自检: 北京 {now.strftime('%Y-%m-%d %H:%M:%S')} | "
         f"UTC {now.astimezone(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} | "
         f"本机 {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S %Z')}")
    immediate = str(os.environ.get("FORCE_IMMEDIATE", "")).strip().lower() in ("1", "true", "yes", "on")
    # 标记检查提前到登录之前：心跳全天候拉起的 run 在标记存在时秒退，
    # 避免每 10 分钟一次真实登录触发风控。
    if not immediate and done_flag_exists():
        _log("今日已处理完毕，本轮作废（秒退，不登录）")
        return 0
    gh, gm = (int(x) for x in cfg["grab_time"].split(":")[:2])
    open_at = datetime.datetime.combine(now.date(), datetime.time(gh, gm), tzinfo=TZ)
    # 超星规则：开始时段必须 ≥ 当前时间，故补抢窗口到"开始时段"开始前为止
    sh, sm = (int(x) for x in cfg["start_time"].split(":")[:2])
    start_at = datetime.datetime.combine(now.date(), datetime.time(sh, sm), tzinfo=TZ)
    if start_at <= now:
        start_at += datetime.timedelta(days=1)
    catchup_until = max(start_at, open_at + datetime.timedelta(hours=1))
    if immediate:
        target = now
        run_now = True
        _log(f"手动触发 → 立即执行一次（{now.strftime('%H:%M:%S')}）")
    elif open_at <= now < catchup_until:
        target = now
        run_now = True
        _log(f"补抢模式：现在 {now.strftime('%H:%M')}，"
             f"{catchup_until.strftime('%H:%M')} 前仍可约当天时段 → 立即执行")
    else:
        target = next_target_datetime(cfg)
        run_now = False
        _log(f"目标放座时刻: {target.isoformat()}（本机时间）")
        # 距放座时刻过久则不空等（schedule 冗余触发时快速退出，省 Actions 额度）
        max_wait = int(cfg.get("max_wait_minutes") or 90) * 60
        if target.timestamp() - now_cn().timestamp() > max_wait:
            _log(f"距放座时刻还有 {(target.timestamp() - now_cn().timestamp()) / 60:.0f} 分钟，"
                 f"超过等待上限 {max_wait // 60} 分钟，本轮跳过")
            return 1

    solver = make_solver(cfg, _log)
    solver.preload_models()

    client = ChaoxingClient(cfg["username"], cfg["password"])
    login_lead = int(cfg.get("login_lead_minutes") or 10) * 60
    wait_to(target.timestamp() - login_lead)
    _log(f"开始提前登录（放座前 {login_lead // 60} 分钟）...")
    while True:
        if not run_now and time.time() > target.timestamp() - 20:
            _log("登录窗口已贻误，放弃本轮")
            return 1
        try:
            client.login()
            _log("[OK] 提前登录成功")
            break
        except Exception as e:
            _log(f"登录失败: {e}，60 秒后重试")
            time.sleep(60)

    # 到点才解题：validate 只保 5 分钟，提前解出来到提交时已过期作废，
    # 还会白耗失败次数（风控累积），所以不做提前预刷。
    wait_to(target.timestamp() - 3)
    # 排队等待的 run 醒来后先复查标记：今天的活可能已被别的 run 干完了
    if done_flag_exists():
        _log("今日已由其它运行处理完毕，本轮作废")
        return 0
    cap_rounds = int(cfg.get("captcha_max_rounds") or 6)
    _log(f"到点，开始解题（最多 {cap_rounds} 题）...")
    validate = None
    for attempt in range(1, 4):
        try:
            from captcha_click import new_session
            validate = solver.solve(new_session(),
                                    referer=f"{OFFICE}/front/third/apps/seat/select",
                                    max_rounds=cap_rounds,
                                    save_dir=DEBUG_DIR, allow_manual=False)
            _log(f"[OK] 验证码通过: {str(validate)[:40]}...")
            break
        except Exception as e:
            if "后端不可用" in str(e) and attempt < 3:
                _log(f"AI 后端暂时不可用，20 秒后重试({attempt}/3): {str(e)[:60]}")
                time.sleep(20)
                continue
            _log(f"验证码失败({attempt}/3): {str(e)[:80]}")
            break
    day = today_cn()
    if cfg.get("reserve_next_day", True):
        day += datetime.timedelta(days=1)
    day = day.isoformat()
    if not validate:
        # 验证码没拿到就不再用空 captcha 去提交（必被拒，还可能累积风控）
        _log("!!未能取得验证码，本轮放弃提交")
        if not immediate:
            # 手动补抢失败不写标记：不应影响当天的自动流程
            write_done_flag("fail", "验证码未通过（达到题数上限）")
        beep(False)
        push_note(cfg, "抢座未成功", "验证码未能通过，已放弃本轮")
        return 1
    page = None
    try:
        page = client.fetch_seat_page(cfg["room_id"], cfg["seat_num"])
        if not page["enc_salt"]:
            (DEBUG_DIR / "seat_page_fail.html").write_text(page["html"], encoding="utf-8")
            _log("!!座位页 submit_enc 盐值提取失败（页面已保存），本轮中止")
            beep(False)
            return 1
    except Exception as e:
        _log(f"!!座位页获取失败: {e}，本轮中止")
        beep(False)
        return 1

    info = client.build_submit(
        room_id=cfg["room_id"], seat_num=cfg["seat_num"], day=day,
        start=cfg["start_time"], end=cfg["end_time"],
        captcha=validate or "", enc_salt=page["enc_salt"],
    )
    wait_to(target.timestamp())
    if dry_run:
        _log("[演练] 到点命中。完整请求参数如下（未发送）:")
        _log("&".join(f"{k}={v}" for k, v in info.items()))
        beep(True)
        return 0

    # 提交前最后复查：并行 run 可能已成功提交并写了标记（防重复预约与误换座）
    if done_flag_exists():
        _log("提交前复查：今日已由其它运行处理完毕，本轮不提交")
        return 0

    # 座位候选：目标座位优先，其后是"就近"扩展（192 → 191/193 → 190/194 …）
    seats = build_seat_candidates(cfg)
    seat_idx = 0
    current_seat = seats[0]
    seat_tries = 0

    submit_try = 0
    while True:
        resp = client.submit(info)
        if resp.get("success"):
            _log(f"[OK][OK][OK] 抢座成功! 座位 {current_seat}（房间 {cfg['room_id']}）")
            beep(True)
            push_note(cfg, "抢座成功",
                      f"房间 {cfg['room_id']} 座位 {current_seat} "
                      f"{cfg['start_time']}-{cfg['end_time']} 日期 {info['day']}")
            write_done_flag("ok", f"seat={current_seat} {info['day']}")
            return 0
        msg = str(resp)

        # 座位被占 / 不可用 → 换到相邻座位重试（每次换座需重取该座位的盐值）
        # 换座不计入普通重试次数（submit_try），换座候选用尽才回到普通重试逻辑
        if is_seat_issue(msg) and seat_idx + 1 < len(seats):
            # 换座前复查标记：并行 run 可能刚刚抢成功（本 run 的提交被"已预约"拒绝）
            if done_flag_exists():
                _log("换座前复查：今日已由其它运行抢到，本轮停止换座")
                return 0
            nxt = seats[seat_idx + 1]
            seat_idx += 1
            seat_tries += 1
            _log(f"座位 {current_seat} 不可用 → 改用相邻座位 {nxt}（第 {seat_tries} 次换座）")
            try:
                npage = client.fetch_seat_page(cfg["room_id"], nxt)
            except Exception as e:
                _log(f"取座位 {nxt} 页面失败: {str(e)[:80]}，继续下一个候选")
                continue
            if not npage.get("enc_salt"):
                _log(f"座位 {nxt} 无有效盐值（可能不存在），继续下一个候选")
                continue
            # 验证码一次提交即失效（或与座位页绑定）：换座后必须重新解题，
            # 否则新座位的提交必被"验证码校验未通过"拒绝（2026-12-20 账号2 实测）
            try:
                from captcha_click import new_session
                validate = solver.solve(new_session(),
                                        referer=f"{OFFICE}/front/third/apps/seat/select",
                                        max_rounds=cap_rounds,
                                        save_dir=DEBUG_DIR, allow_manual=False)
                _log(f"[OK] 换座后重新解题通过: {str(validate)[:40]}...")
            except Exception as e:
                _log(f"换座后解题失败: {str(e)[:80]}，继续下一个候选")
                continue
            current_seat = nxt
            info = client.build_submit(
                room_id=cfg["room_id"], seat_num=nxt, day=day,
                start=cfg["start_time"], end=cfg["end_time"],
                captcha=validate or "", enc_salt=npage["enc_salt"],
            )
            continue

        submit_try += 1
        _log(f"第 {submit_try} 次提交失败: {str(resp)[:200]}")
        if submit_try >= max_attempts:
            break
        if "验证" in msg or "token" in msg.lower() or validate is None:
            _log("疑似验证码/凭证问题 → 重新实时取验证码与座位页盐值...")
            try:
                from captcha_click import new_session
                new_validate = solver.solve(new_session(),
                                            referer=f"{OFFICE}/front/third/apps/seat/select",
                                            max_rounds=3,
                                            save_dir=DEBUG_DIR, allow_manual=False)
                page = client.fetch_seat_page(cfg["room_id"], current_seat)
                info = client.build_submit(
                    room_id=cfg["room_id"], seat_num=current_seat, day=day,
                    start=cfg["start_time"], end=cfg["end_time"],
                    captcha=new_validate, enc_salt=page["enc_salt"],
                )
            except Exception as e:
                _log(f"实时重取失败: {e}")
                break
        if "时间" in msg:
            time.sleep(random.uniform(0.5, 1.0))
        else:
            time.sleep(random.uniform(2.0, 4.0))
    _log("本轮抢座结束(未成功)。日志已存 debug_median。")
    beep(False)
    push_note(cfg, "抢座未成功", f"房间 {cfg['room_id']} 座位 {current_seat}，详见日志")
    if not immediate:
        # 手动补抢失败不写标记：不应影响当天的自动流程
        write_done_flag("fail", "今日已放弃（达到重试上限）")
    return 1


RESERVE_PENDING_STATUS = {0, 3, 5}   # 待签到/暂离/其他可签到状态
RESERVE_ACTIVE_STATUS = {1, 3, 5}    # 已签到/暂离，可退座
RESERVE_SIGNED_STATUS = 1


def _reserve_status(item):
    try:
        return int(item.get("status"))
    except (TypeError, ValueError):
        return -1


def _fmt_reserve(item):
    return f"座位{item.get('seatNum')}（记录{item.get('id')}，状态{item.get('status')}）"


def _today_reserve_items(cfg, _log):
    client = ChaoxingClient(cfg["username"], cfg["password"])
    client.login()
    today = today_cn().isoformat()
    items = [x for x in client.my_reservations() if str(x.get("today") or "") == today]
    _log(f"今日预约记录 {len(items)} 条")
    return client, items


def cmd_sign(cfg, _log):
    """签到：定位校验只在前端，服务端 sign 接口仅按预约记录 id 标记"""
    client, items = _today_reserve_items(cfg, _log)
    pending = [x for x in items if _reserve_status(x) in RESERVE_PENDING_STATUS]
    if not pending:
        signed = [x for x in items if _reserve_status(x) == RESERVE_SIGNED_STATUS]
        if signed:
            _log(f"今日已签到（{_fmt_reserve(signed[0])}），无需重复签到")
        else:
            _log("今日没有可签到的预约记录，跳过")
        return 0
    target = min(pending, key=lambda x: int(x.get("startTime") or 0))
    _log(f"开始签到：{_fmt_reserve(target)}")
    for attempt in range(1, 4):
        resp = client.sign(target.get("id"))
        msg = str(resp.get("msg") or resp)
        if resp.get("success"):
            _log(f"[OK] 签到成功：{_fmt_reserve(target)}")
            return 0
        if "已签到" in msg:
            _log(f"[OK] 服务端显示已签到：{_fmt_reserve(target)}")
            return 0
        _log(f"第 {attempt} 次签到失败: {msg[:200]}")
        if attempt < 3:
            time.sleep(10)
    _log("!!签到最终失败（可能未到签到时间或被服务端限制）")
    return 1


def cmd_signback(cfg, _log):
    """签退：对今日使用中/暂离的预约调用 signback 接口"""
    client, items = _today_reserve_items(cfg, _log)
    active = [x for x in items if _reserve_status(x) in RESERVE_ACTIVE_STATUS]
    if not active:
        _log("今日没有可签退的预约记录，跳过")
        return 0
    target = max(active, key=lambda x: int(x.get("startTime") or 0))
    _log(f"开始签退：{_fmt_reserve(target)}")
    resp = client.signback(target.get("id"))
    msg = str(resp.get("msg") or resp)
    if resp.get("success"):
        _log(f"[OK] 签退成功：{_fmt_reserve(target)}")
        return 0
    _log(f"!!签退失败: {msg[:200]}")
    return 1


def cmd_loop(cfg, _log):
    """常驻模式：每天到点自动抢座，用户只需启动一次，无需早起"""
    _log("[loop] 常驻模式启动：每天自动执行抢座（Ctrl+C 退出）")
    now = now_cn()
    grab_at = datetime.time.fromisoformat(cfg.get("grab_time", "07:00:00"))
    if now > datetime.datetime.combine(now.date(), grab_at, tzinfo=TZ) and cfg.get("loop_backfill", True):
        _log("[loop] 今日放座时刻已过，先立即补抢一次今天的座位")
        try:
            cmd_once(cfg, _log)
        except Exception as e:
            _log(f"[loop] 补抢异常: {e}")
    while True:
        try:
            cmd_grab(cfg, _log)
        except (CaptchaError, ChaoxingError) as e:
            _log(f"[loop] 本轮异常: {e}")
        except Exception as e:
            _log(f"[loop] 本轮未处理异常: {e}")
        now = now_cn()
        nxt = (now + datetime.timedelta(days=1)).replace(
            hour=int(cfg.get("loop_start_hour", 6)), minute=30, second=0, microsecond=0)
        if nxt <= now:
            nxt += datetime.timedelta(days=1)
        _log(f"[loop] 下一轮将于 {nxt} 开始")
        wait_to(nxt.timestamp())


def main():
    init_debug_dir()
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(0)
    mode = args[0].lower()
    if mode == "template":
        write_config_template()
        print(f"config.json 已生成/重置: {BASE_DIR / 'config.json'}")
        return
    cfg = load_config()
    dispatch = {
        "manualcaptcha": cmd_manualcaptcha,
        "captcha": cmd_captcha,
        "test": cmd_test,
        "room": cmd_room,
        "dryrun": cmd_dryrun,
        "once": cmd_once,
        "grab": cmd_grab,
        "sign": cmd_sign,
        "signback": cmd_signback,
        "loop": cmd_loop,
    }
    if mode not in dispatch:
        print(f"未知模式: {mode}，可用模式: template/manualcaptcha/captcha/test/room/dryrun/once/grab/sign/signback/loop")
        sys.exit(1)
    try:
        code = dispatch[mode](cfg, log)
    except (CaptchaError, ChaoxingError) as e:
        log(f"[错误] {e}")
        code = 1
    except KeyboardInterrupt:
        log("用户中断")
        code = 130
    sys.exit(code or 0)


if __name__ == "__main__":
    main()
