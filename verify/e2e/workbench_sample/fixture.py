"""Synthetic, fixed workbench snapshot for SPEC-003."""
from difflib import unified_diff

TITLES = [
    "离线地图的增量更新与跨城市缓存失效策略", "夜间班次筛选",
    "换乘提醒与跨日联程票的退改规则调整", "换乘提醒的语音播报",
    "到站时间校准", "异常订单对账", "站点别名索引", "票价日历",
    "线路图例", "跨日时间比较", "站内步行距离", "退票进度订阅",
]
PROJECTS = [dict(name=name, spec_count=6, root_path="X:/demo/" + name) for name in ("远行", "站台")]
ASSETS = [
    dict(slug=f"trip-{i}", code=f"{'LESSON' if i == 10 else 'SPEC'}-{i:03}",
         title=title, project=PROJECTS[(i + 1) % 2]["name"], doc_date=f"2026-12-{31-i}",
         kind="lesson" if i == 10 else "spec",
         status=("draft" if i <= 2 else "in_progress" if i <= 5 else
                 "saved" if i <= 10 else "archived"))
    for i, title in enumerate(TITLES, 1)
]
TARGET = ASSETS[2]
SESSIONS = [
    dict(session_id="main-trip", mode="coding", status="waiting", agent="Codex", effort="high"),
    dict(session_id="test-trip", mode="verify", status="running", label="票务"),
    dict(session_id="chat-trip", mode="chat", status="idle", label="时区核对"),
]
TARGET.update(session=SESSIONS[0], sessions=SESSIONS)
CONTENT = f"""# {TARGET['title']}

> 远行 · 票务体验组　|　适用于同一订单内的两段行程

## 提醒时机

旅客在抵达中转站前 **30 分钟** 收到一次换乘提醒。若首段晚点，以最近一次同步的预计到达时间为准。

倒计时跨过午夜时，仍按出发站当地日期查找原订单。旅客无需重新订阅。

## 退改规则

- 已过首段检票时间时，仅允许改签第二段。
- 退票前展示两段费用明细。
- 首段取消时，保留第二段座位至旅客确认。

## 跨日示例

| 抵达 | 接续发车 | 处理 |
|---|---|---|
| 23:40 | 次日 00:25 | 提前提醒 |
| 23:58 | 次日 00:10 | 提示换乘风险 |

## 验收路径
""" + "".join(
    f"\n### {i}. {case}\n\n打开订单详情，核对抵达日期和下一程站台。返回列表后再次进入，确认提醒记录只出现一次。\n"
    for i, case in enumerate(("首段晚点", "改签成功", "次日接续", "离线重连", "跨区换乘", "撤回申请",
                              "首段停运", "接续取消", "行程结束", "重复订阅", "多位旅客", "临时换站"), 1)
)
OLD = CONTENT.replace("30 分钟", "15 分钟").replace("退票前展示两段费用明细。", "退票时仅展示合计金额。").replace(
    "- 首段取消时，保留第二段座位至旅客确认。\n", "")
DIFF = "".join(unified_diff(OLD.splitlines(True), CONTENT.splitlines(True),
                            "a/trip.md", "b/trip.md", n=2))
DETAIL = dict(TARGET, project_root_path=PROJECTS[0]["root_path"], content=CONTENT,
              diff=DIFF, ext_links=[dict(label="原型", url="https://example.invalid")],
              phases=[dict(id=f"P{i}", title=name, done=done, total=2, completed=done == 2)
                      for i, (name, done) in enumerate([("订单匹配", 2), ("提醒与退改", 2),
                                                       ("跨日联程回归与异常订单复核", 0)], 1)],
              workflow=dict(wf="P2", task="review", review_round=2, max_rounds=2,
                            gate_reason="等待人工确认：首段取消后是否保留第二段座位？"))
OUTPUT = """Codex  /  远行   SPEC-003

› 复核 P2 的退改规则与跨日用例

• 已读取 trip.md 和联程票用例
  ✓ 提醒时间已更新为 30 分钟
  ✓ 跨日订单匹配通过

• 还有一项业务规则需要确认。
  首段取消后是否保留第二段座位？

  1. 保留，等待旅客确认
  2. 释放，通知旅客重新预订

等待人工确认  ·  请输入选项
› """.replace("\n", "\r\n")
