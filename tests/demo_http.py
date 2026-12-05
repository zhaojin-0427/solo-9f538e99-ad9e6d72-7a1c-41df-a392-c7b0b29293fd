"""对已运行的服务跑一遍真实 HTTP 流程演示（标准库实现，无需 requests）。

用法：python tests/demo_http.py http://127.0.0.1:5000
"""

import http.cookiejar
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:5000"

cj = http.cookiejar.CookieJar()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(cj), NoRedirect
)


def get(path):
    with opener.open(BASE + path) as resp:
        return resp.status, resp.read().decode()


def post(path, data):
    body = urllib.parse.urlencode(data).encode()
    try:
        with opener.open(BASE + path, body) as resp:
            return resp.status, resp.headers.get("Location"), resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Location"), exc.read().decode()


def sid_of(location):
    return int(location.rstrip("/").split("/")[-1])


def field(page, name):
    pattern = re.compile(
        r'name="%s"[^>]*\n\s*value="([0-9]+)"' % name
    )
    match = pattern.search(page)
    return match.group(1) if match else None


def api(session_id):
    return json.loads(get(f"/api/sessions/{session_id}")[1])


def main():
    print("== 正常对时：针 3 / 下一次 5 → 目标 6，限额 8，省响方案 ==")
    status, location, _ = post("/sessions", {
        "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
        "strategy": "min_strikes",
    })
    sid = sid_of(location)
    data = api(sid)
    print("  计划步数", len(data["steps"]),
          [(s["action_label"], s["hours"], s["planned_strikes"]) for s in data["steps"]])
    step = 0
    while True:
        _, page = get(f"/sessions/{sid}")
        values = [field(page, "actual_hand"), field(page, "actual_next"),
                  field(page, "actual_strikes")]
        if not values[0]:
            break
        step += 1
        post(f"/sessions/{sid}/confirm", {
            "actual_hand": values[0], "actual_next": values[1],
            "actual_strikes": values[2],
        })
    data = api(sid)
    print(f"  回填 {step} 步后：状态 {data['status']}，针 {data['hand']}，"
          f"下一次 {data['next_strike']}，已放响 {data['used']} 轮，"
          f"对齐 {data['aligned']}")

    print("== 异常续排：针 3 / 下一次 5 → 目标 6，限额 8；第一步只拨到 4 点、"
          "下一次 6、放响 1 轮 ==")
    status, location, _ = post("/sessions", {
        "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
        "strategy": "min_strikes",
    })
    sid2 = sid_of(location)
    post(f"/sessions/{sid2}/confirm", {
        "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
    })
    data = api(sid2)
    print(f"  修订 v{data['revision']}，已放响 {data['used']}，剩余 {data['remaining']}，"
          f"新步骤 {[(s['action_label'], s['hours'], s['planned_strikes']) for s in data['steps']]}")
    print(f"  旧步骤 {len(data['history'])} 条，其中已收起 "
          f"{sum(1 for s in data['history'] if s['status'] == 'superseded')} 条")
    while True:
        _, page = get(f"/sessions/{sid2}")
        values = [field(page, "actual_hand"), field(page, "actual_next"),
                  field(page, "actual_strikes")]
        if not values[0]:
            break
        post(f"/sessions/{sid2}/confirm", {
            "actual_hand": values[0], "actual_next": values[1],
            "actual_strikes": values[2],
        })
    data = api(sid2)
    print(f"  续排完成：状态 {data['status']}，针 {data['hand']}，"
          f"下一次 {data['next_strike']}，已放响 {data['used']}")

    print("== 建单即无解：限额不足 ==")
    status, location, _ = post("/sessions", {
        "hand": 1, "next_strike": 1, "target": 2, "limit": 0,
        "strategy": "min_strikes",
    })
    sid3 = sid_of(location)
    data = api(sid3)
    print(f"  状态 {data['status']}，原因：{data['stop_reason']}")

    print("== 异常后额度耗尽：停工 ==")
    status, location, _ = post("/sessions", {
        "hand": 9, "next_strike": 10, "target": 12, "limit": 3,
        "strategy": "min_strikes",
    })
    sid4 = sid_of(location)
    post(f"/sessions/{sid4}/confirm", {
        "actual_hand": 11, "actual_next": 10, "actual_strikes": 3,
    })
    data = api(sid4)
    print(f"  状态 {data['status']}，已放响 {data['used']}，原因：{data['stop_reason']}")

    print("== 省脱方案 ==")
    status, location, _ = post("/sessions", {
        "hand": 3, "next_strike": 5, "target": 6, "limit": 14,
        "strategy": "min_disengage",
    })
    sid5 = sid_of(location)
    data = api(sid5)
    print(f"  步骤 {[(s['action_label'], s['hours'], s['planned_strikes']) for s in data['steps']]}，"
          f"计划放响 {sum(s['planned_strikes'] for s in data['steps'])} 轮")


def complete_session(hand, next_strike, target, limit):
    """建单并按计划回填到完工，返回完工单 id。"""
    _, location, _ = post("/sessions", {
        "hand": hand, "next_strike": next_strike, "target": target,
        "limit": limit, "strategy": "min_strikes",
    })
    sid = sid_of(location)
    while True:
        _, page = get(f"/sessions/{sid}")
        values = [field(page, "actual_hand"), field(page, "actual_next"),
                  field(page, "actual_strikes")]
        if not values[0]:
            break
        post(f"/sessions/{sid}/confirm", {
            "actual_hand": values[0], "actual_next": values[1],
            "actual_strikes": values[2],
        })
    data = api(sid)
    assert data["status"] == "completed", data["status"]
    print(f"  完工单 #{sid}：下一次敲击数 {data['next_strike']}")
    return sid


def check_api(check_id):
    return json.loads(get(f"/api/checks/{check_id}")[1])


def demo_checks():
    print("== 两钟合录核对：先备两张完工单 ==")
    sid_a = complete_session(3, 5, 6, 8)   # 完工时 next_strike=7
    sid_b = complete_session(1, 1, 2, 2)   # 完工时 next_strike=3

    print("== 场景 1：两座都敲齐 ==")
    sounds = []
    for k in range(7):
        sounds.append(1000 + k * 1000 + 5)   # A 钟 7 声
    for k in range(3):
        sounds.append(1500 + k * 800 - 4)    # B 钟 3 声
    sounds.sort()
    _, location, _ = post("/checks", {
        "session_a": sid_a, "session_b": sid_b,
        "first_a": 1000, "interval_a": 1000, "jitter_a": 30,
        "first_b": 1500, "interval_b": 800, "jitter_b": 30,
        "sounds": ",".join(str(s) for s in sounds),
    })
    cid = sid_of(location)
    data = check_api(cid)
    r = data["result"]
    print(f"  结论：{r['verdict_label']}；相容分法 {len(r['solutions'])} 种，"
          f"漏敲可能 {r['possible_miss_sources'] or '无'}")

    print("== 场景 2：A 钟漏第 2 击，漏后节拍照旧 ==")
    miss_sounds = [t for t in sounds if t != 2005]
    _, location, _ = post("/checks", {
        "session_a": sid_a, "session_b": sid_b,
        "first_a": 1000, "interval_a": 1000, "jitter_a": 30,
        "first_b": 1500, "interval_b": 800, "jitter_b": 30,
        "sounds": ",".join(str(s) for s in miss_sounds),
    })
    cid2 = sid_of(location)
    r = check_api(cid2)["result"]
    print(f"  结论：{r['verdict_label']}；漏敲 {r['solutions'][0]['misses']}")

    print("== 场景 3：归属不明（两钟同节奏，同刻一声缺失），靠标注定案 ==")
    # 两钟都按 1000ms 间隔、1000ms 首击；A 敲 7、B 敲 3，共 10 击，录 9 声
    amb = [1002, 1008, 2003, 3001, 3009, 4002, 5005, 6004, 7006]
    _, location, _ = post("/checks", {
        "session_a": sid_a, "session_b": sid_b,
        "first_a": 1000, "interval_a": 1000, "jitter_a": 30,
        "first_b": 1000, "interval_b": 1000, "jitter_b": 30,
        "sounds": ",".join(str(s) for s in amb),
    })
    cid3 = sid_of(location)
    r = check_api(cid3)["result"]
    print(f"  初次结论：{r['verdict_label']}；漏敲可能来源 {r['possible_miss_sources']}，"
          f"分法 {len(r['solutions'])} 种")
    # 把第 3 声（index 2，2003ms）标给 B 钟 -> 只能是 A 漏第 2 击
    post(f"/checks/{cid3}/label", {"sound_index": 2, "source": "B"})
    r = check_api(cid3)["result"]
    print(f"  把 2003ms 标给 B 钟后：{r['verdict_label']}；"
          f"漏敲 {r['solutions'][0]['misses']}")

    print("== 场景 4：标注冲突 -> 退回，原标注与结果照旧 ==")
    status, _, page = post(f"/checks/{cid3}/label",
                           {"sound_index": 0, "source": "A"})
    before = check_api(cid3)
    # 同刻的第 2 声（index 1）也硬标 A，B 首击无处可对 -> 全部分法失效
    status, _, _ = post(f"/checks/{cid3}/label",
                        {"sound_index": 1, "source": "A"})
    after = check_api(cid3)
    print(f"  冲突标注后 labels 仍为 {after['labels']}（应为 {{'2': 'B', '0': 'A'}}），"
          f"结论仍为 {after['result']['verdict_label']}")
    print("  退回流水：", [e["kind"] for e in after["events"] if e["kind"] == "label_rejected"])

    print("== 场景 5：实录无相符分法 -> 提示重听 ==")
    _, location, _ = post("/checks", {
        "session_a": sid_a, "session_b": sid_b,
        "first_a": 1000, "interval_a": 1000, "jitter_a": 30,
        "first_b": 1500, "interval_b": 800, "jitter_b": 30,
        "sounds": ",".join(str(i) for i in range(1, 11)),
    })
    cid4 = sid_of(location)
    r = check_api(cid4)["result"]
    print(f"  feasible={r['feasible']}，结论：{r['verdict_label']}；原因：{r['reason'][:40]}...")


if __name__ == "__main__":
    main()
    demo_checks()
