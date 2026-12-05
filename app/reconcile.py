"""两钟合录核对器（纯逻辑，不依赖 Flask / SQLite）。

输入
----
两座钟各自的参数（钟 A / 钟 B）：

- ``count``：应敲数（取自完工单的“下一次敲击数”，即本轮该钟要敲的下数）；
- ``first``：预计首击时刻（以录音起点计，毫秒）；
- ``interval``：固定击打间隔（毫秒）；
- ``jitter``：整轮早响 / 晚响的浮动量（毫秒）。同一座钟整轮共用一个
  整数偏移 ``delta``，满足 ``|delta| <= jitter``；
- 抄录的每一声时刻 ``t`` 与某一击 ``first + k*interval`` 对上时还容许
  固定的 ``TRANSCRIBE_TOLERANCE`` 毫秒抄录误差。

因此钟 c 第 k 击（k 从 0 起）的可对上时刻窗口为：

    first_c + k*interval_c + delta_c - T <= t <= 同式 + T,  |delta_c| <= jitter_c

合并写开即（delta 可取的整数区间连续）：

    first_c + k*interval_c - jitter_c - T <= t
                                         <= first_c + k*interval_c + jitter_c + T

匹配规则
--------
1. 每一声实录都必须对上某一击，每一击最多对上一声（一对一）。
2. 同一座钟的第 k 击对上的实录声，时间顺序必须随 k 递增（同钟先敲的击
   不可能录在后面）。
3. 两座合计至多漏一击；漏击之后该钟的节拍照旧（后续击仍按原间隔排列）。
4. 师傅可对某一声标注来源（A / B），分法必须与全部标注相容。

求解采用带回溯的顺序枚举：按实录声从早到晚逐声处理，每声要么对上 A 的
下一击、要么对上 B 的下一击；若某一击没有任何声可对，则记为该钟漏击
（全程至多一次）。规模上限为 12 + 12 = 24 声，搜索空间很小。
"""

from __future__ import annotations

from dataclasses import dataclass, field

TRANSCRIBE_TOLERANCE = 20
MAX_SOLUTIONS = 64
SOURCE_A = "A"
SOURCE_B = "B"
SOURCES = (SOURCE_A, SOURCE_B)


class ReconcileError(ValueError):
    """输入参数不合法。"""


@dataclass(frozen=True)
class ClockSpec:
    """一座钟的核对参数。"""

    source: str
    count: int
    first: int
    interval: int
    jitter: int

    def base(self, strike: int) -> int:
        """第 strike 击（0 起）的预计时刻（不含整轮偏移）。"""
        return self.first + strike * self.interval

    def window(self, strike: int) -> tuple[int, int]:
        """第 strike 击可对上的实录时刻闭区间 [lo, hi]。"""
        center = self.base(strike)
        slack = self.jitter + TRANSCRIBE_TOLERANCE
        return center - slack, center + slack

    def can_match(self, strike: int, sound_time: int) -> bool:
        lo, hi = self.window(strike)
        return lo <= sound_time <= hi


@dataclass
class Solution:
    """一种可行分法。

    assign：{实录声序号: 来源}，只含被对上的声；
    漏击的那一声在实录里不存在，故不会出现在 assign 中。
    """

    assign: dict[int, str]
    misses: dict[str, int]  # 来源 -> 漏掉的是第几击（1 起，人类口径）

    @property
    def miss_source(self) -> str | None:
        return next(iter(self.misses), None)


@dataclass
class ReconcileResult:
    feasible: bool
    reason: str
    verdict: str  # complete | miss_a | miss_b | ambiguous | no_match
    verdict_label: str
    solutions: list[Solution] = field(default_factory=list)
    truncated: bool = False

    @property
    def possible_miss_sources(self) -> list[str]:
        return sorted({s.miss_source for s in self.solutions if s.miss_source})


def validate_spec(source: str, count: int, first: int,
                  interval: int, jitter: int) -> ClockSpec:
    if source not in SOURCES:
        raise ReconcileError("钟的来源代号必须是 A 或 B")
    if not isinstance(count, int) or isinstance(count, bool):
        raise ReconcileError(f"{source} 钟应敲数必须是整数")
    if not 1 <= count <= 12:
        raise ReconcileError(f"{source} 钟应敲数必须在 1..12 之间")
    for name, value in (("预计首击时刻", first), ("击打间隔", interval),
                        ("浮动毫秒数", jitter)):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ReconcileError(f"{source} 钟{name}必须是整数（毫秒）")
    if first < 0:
        raise ReconcileError(f"{source} 钟预计首击时刻不能为负")
    if interval <= 0:
        raise ReconcileError(f"{source} 钟击打间隔必须是正整数")
    if jitter < 0:
        raise ReconcileError(f"{source} 钟浮动毫秒数不能为负")
    return ClockSpec(source, count, first, interval, jitter)


def normalize_sounds(sounds) -> list[int]:
    """把抄录时刻规范化为升序整数列表；允许两钟同时敲（时刻可重复）。"""
    if not isinstance(sounds, (list, tuple)):
        raise ReconcileError("实录时刻必须是列表")
    normalized: list[int] = []
    for raw in sounds:
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ReconcileError("每声实录时刻必须是整数（毫秒）")
        if raw < 0:
            raise ReconcileError("实录时刻不能为负")
        normalized.append(raw)
    normalized.sort()
    return normalized


def normalize_labels(labels, sound_count: int) -> dict[int, str]:
    """把 {声序号(0起): 来源} 的标注规范化；键越界 / 来源非法都拒绝。"""
    if labels is None:
        return {}
    if not isinstance(labels, dict):
        raise ReconcileError("标注必须是声序号到来源的映射")
    cleaned: dict[int, str] = {}
    for key, value in labels.items():
        if isinstance(key, bool) or not isinstance(key, int):
            raise ReconcileError("标注的声序号必须是整数")
        if not 0 <= key < sound_count:
            raise ReconcileError(f"标注指向了不存在的第 {key + 1} 声")
        if value not in SOURCES:
            raise ReconcileError("标注来源必须是 A 或 B")
        cleaned[key] = value
    return cleaned


def reconcile(clock_a: ClockSpec, clock_b: ClockSpec,
              sounds: list[int], labels: dict[int, str] | None = None,
              max_solutions: int = MAX_SOLUTIONS) -> ReconcileResult:
    """求两座钟与一段实录之间所有相容分法（至多 max_solutions 种）。"""
    sounds = normalize_sounds(sounds)
    labels = normalize_labels(labels, len(sounds))

    expected = clock_a.count + clock_b.count
    if len(sounds) not in (expected, expected - 1):
        return ReconcileResult(
            False,
            f"两钟应敲合计 {expected} 下，至多漏 1 下，实录应有 "
            f"{expected - 1} 或 {expected} 声，实际抄录 {len(sounds)} 声，"
            "没有相符的分法，请重听录音核对抄录。",
            "no_match", "无相符分法，请重听",
        )

    miss_allowed = expected - len(sounds)  # 0：必须全齐；1：恰好漏一击
    solutions: list[Solution] = []
    seen: set[tuple] = set()  # 同一归属 + 同一漏击只保留一份（偏移不同不另计）
    truncated = False

    def dfs(sound_idx: int, strike_a: int, strike_b: int,
            miss_left: int, assign: dict[int, str],
            misses: dict[str, int]) -> None:
        nonlocal truncated
        if truncated:
            return
        if sound_idx == len(sounds):
            # 尾部未对上的击只能作为漏击，且总数不得超过 miss_left。
            remaining = (clock_a.count - strike_a) + (clock_b.count - strike_b)
            if remaining > miss_left:
                return
            tail_miss: dict[str, int] = {}
            if remaining:
                if clock_a.count > strike_a:
                    # 一次只剩一击可漏（remaining <= 1）。
                    tail_miss[SOURCE_A] = strike_a + 1
                else:
                    tail_miss[SOURCE_B] = strike_b + 1
            key = (tuple(sorted(assign.items())),
                   tuple(sorted({**misses, **tail_miss}.items())))
            if key in seen:
                return
            seen.add(key)
            solutions.append(
                Solution(dict(assign), dict(misses, **tail_miss)))
            if len(solutions) >= max_solutions:
                truncated = True
            return

        time = sounds[sound_idx]

        # 把时刻相同的一声（两钟同时敲时会有重复时刻）作为一组处理：
        # 组内各声可在 A/B 的当前击之间任意配对，不受先后顺序限制。
        group = [sound_idx]
        probe = sound_idx + 1
        while probe < len(sounds) and sounds[probe] == time:
            group.append(probe)
            probe += 1

        def assign_group(pos: int, sa: int, sb: int, ml: int) -> None:
            """为同刻组逐声配对；ml 为剩余可漏数，漏击只能发生在组与组之间。"""
            if truncated:
                return
            if pos == len(group):
                dfs(probe, sa, sb, ml, assign, misses)
                return
            idx = group[pos]
            wanted = labels.get(idx)
            if wanted in (None, SOURCE_A) and sa < clock_a.count \
                    and clock_a.can_match(sa, time):
                assign[idx] = SOURCE_A
                assign_group(pos + 1, sa + 1, sb, ml)
                del assign[idx]
                if truncated:
                    return
            if wanted in (None, SOURCE_B) and sb < clock_b.count \
                    and clock_b.can_match(sb, time):
                assign[idx] = SOURCE_B
                assign_group(pos + 1, sa, sb + 1, ml)
                del assign[idx]

        assign_group(0, strike_a, strike_b, miss_left)
        if truncated:
            return

        # 漏击分支：当前击与这一组的时刻对不上（真漏的击无声可对），
        # 跳过该击、节拍照旧；同刻组里的声仍留给后续击。
        if miss_left > 0:
            if strike_a < clock_a.count and not clock_a.can_match(strike_a, time):
                # 若组内有声被硬标成 A，则 A 击不能漏。
                if not any(labels.get(i) == SOURCE_A for i in group):
                    misses[SOURCE_A] = strike_a + 1
                    dfs(sound_idx, strike_a + 1, strike_b,
                        miss_left - 1, assign, misses)
                    misses.clear()
                    if truncated:
                        return
            if strike_b < clock_b.count and not clock_b.can_match(strike_b, time):
                if not any(labels.get(i) == SOURCE_B for i in group):
                    misses[SOURCE_B] = strike_b + 1
                    dfs(sound_idx, strike_a, strike_b + 1,
                        miss_left - 1, assign, misses)
                    misses.clear()

    dfs(0, 0, 0, miss_allowed, {}, {})

    if not solutions:
        return ReconcileResult(
            False,
            "按给定的首击、间隔、浮动与 20 毫秒抄录误差，找不到满足"
            "“每声对一击、每击至多一声、合计至多漏一击”的分法，请重听录音。",
            "no_match", "无相符分法，请重听",
        )

    miss_sources = sorted({s.miss_source for s in solutions if s.miss_source})
    if not miss_sources:
        verdict, label = "complete", "两座都敲齐了"
        reason = f"找到 {len(solutions)} 种分法，全部显示两座钟各敲齐 " \
                 f"{clock_a.count} / {clock_b.count} 下，没有漏敲。"
    elif len(miss_sources) == 1:
        src = miss_sources[0]
        spec = clock_a if src == SOURCE_A else clock_b
        strike = next(s.misses[src] for s in solutions if s.miss_source == src)
        verdict = "miss_a" if src == SOURCE_A else "miss_b"
        label = f"{src} 钟漏敲第 {strike} 击"
        reason = (f"所有相容分法都指向 {src} 钟漏敲：漏的是第 {strike} 击"
                  f"（预计 {spec.base(strike - 1)} 毫秒附近），漏击后节拍照旧。")
    else:
        verdict, label = "ambiguous", "归属不明：两座都可能漏敲"
        reason = ("存在多类相容分法：A 钟漏敲与 B 钟漏敲都讲得通，"
                  "无法仅凭时刻定案，请按下面的逐声归属重听录音，"
                  "并给能听清的声标注来源。")
    return ReconcileResult(True, reason, verdict, label, solutions, truncated)
