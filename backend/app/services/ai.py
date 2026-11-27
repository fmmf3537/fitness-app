"""AI 报告服务：V1-3 单次训练点评（session_review）+ V1-4 下次训练建议（next_advice）。

纪律：
- prompt 组装函数纯函数化，方便测试；
- 历史与恢复数据查询独立封装，便于 mock；
- 生成失败抛 LLMError，由调用方（daily_sync）捕获并写 job_run，不阻塞主流程；
- 不直接操作 HTTP，统一调用 adapters/llm.chat；
- next_advice 只读 xunji_plan 本地缓存，不在生成时发起网络请求（限频纪律）；
- next_advice 的 AI 输出必须通过结构化 JSON 校验（含标准动作名白名单）才允许落库。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters import llm
from app import models as models_module
from app.models import (
    AIReport,
    BodyMetric,
    GarminActivity,
    GarminDaily,
    JobRun,
    LLMCall,
    Workout,
    WorkoutSetHr,
    XunjiPlan,
)
from app.movements import load_movement_names
# V2-8：计划缓存解析原语提取到 services/plans.py 共享（禁止复制粘贴）
from app.services import plans as plan_service
from app.services.plans import normalize_plan_movement as _normalize_plan_movement
from app.services.plans import parse_json as _parse_json

logger = logging.getLogger(__name__)

PROMPT_SECTIONS = ("完成质量", "与历史对比", "恢复评估", "注意事项")

# V4-1 F1：佳明 activityType.typeKey → 中文显示名（覆盖 18 个常见有氧/无训记动作场景）
ACTIVITY_TYPE_ZH: dict[str, str] = {
    "badminton": "羽毛球",
    "running": "跑步",
    "treadmill_running": "跑步机跑步",
    "cycling": "骑行",
    "indoor_cycling": "室内骑行",
    "lap_swimming": "泳池游泳",
    "swimming": "游泳",
    "walking": "步行",
    "hiking": "徒步",
    "strength_training": "力量训练",
    "elliptical": "椭圆机",
    "indoor_rowing": "划船机",
    "yoga": "瑜伽",
    "basketball": "篮球",
    "soccer": "足球",
    "tennis": "网球",
    "table_tennis": "乒乓球",
    "jump_rope": "跳绳",
}


def activity_type_zh(type_key: str | None) -> str:
    """佳明 typeKey → 中文显示名。

    命中映射返回中文；未命中的非空 typeKey 原样返回；None/空串返回『未知类型』。
    """
    if type_key is None:
        return "未知类型"
    if isinstance(type_key, str) and not type_key.strip():
        return "未知类型"
    return ACTIVITY_TYPE_ZH.get(type_key, type_key)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


# V4-2 F2：动作级 exetype 语义（训记 movements 层级，区分辅助/负重/普通）
EXETYPE_ZH: dict[str, str] = {"help": "辅助", "plus_weight": "负重"}


def _normalize_exetype(value) -> str:
    """归一化 exetype：None/空串/空白 → ""；其余 strip 后原样返回。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value)


def query_body_weight(session: Session, day: date) -> float | None:
    """取 day 当天或最近一次 body_metric(type='weight') 的 value；无记录返回 None。"""
    row = (
        session.query(BodyMetric)
        .filter(
            BodyMetric.type == "weight",
            BodyMetric.date <= day,
        )
        .order_by(BodyMetric.date.desc(), BodyMetric.id.desc())
        .first()
    )
    return float(row.value) if row is not None else None


def _parse_movements(workout: Workout) -> list[dict]:
    if not workout.movements_json:
        return []
    try:
        data = json.loads(workout.movements_json)
        if isinstance(data, list):
            return data
    except (json.JSONDecodeError, TypeError):
        pass
    return []


def _format_duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "未知"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时 {minutes % 60} 分钟"


def _format_clock(seconds: int | None) -> str:
    """秒数 → mm:ss（超 1 小时为 h:mm:ss）；非法值返回 '-'。"""
    if seconds is None or seconds < 0:
        return "-"
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_distance(meters: float | None) -> str:
    if meters is None or meters <= 0:
        return "-"
    if meters < 1000:
        return f"{int(round(meters))} 米"
    return f"{meters / 1000:.2f} 公里"


def _format_pace(seconds_per_km: float | None) -> str:
    """秒/公里 → 5'32\"/km；非法值返回 '-'。"""
    if seconds_per_km is None or seconds_per_km <= 0:
        return "-"
    total = int(round(seconds_per_km))
    return f"{total // 60}'{total % 60:02d}\"/km"


# 有氧指标：距离/速度/心率分区在佳明原始 summary 里已有，但融合表不落列，
# 生成点评时按需从 garmin_activity.raw_json 回读（V4-11）。
HR_ZONE_KEYS: tuple[str, ...] = (
    "hrTimeInZone_1",
    "hrTimeInZone_2",
    "hrTimeInZone_3",
    "hrTimeInZone_4",
    "hrTimeInZone_5",
)
# 跑步/步行类用「配速」表达强度，其余有氧（骑行/游泳等）用「速度」。
PACE_ACTIVITY_TYPES: frozenset[str] = frozenset(
    {"running", "treadmill_running", "trail_running", "walking", "hiking"}
)


def _cardio_metrics_from_summary(
    summary: dict, duration_s: int | None
) -> dict | None:
    """从佳明活动 summary 提取有氧指标；距离/速度/分区全无时返回 None。"""
    if not isinstance(summary, dict):
        return None
    distance_m = _float_or_none(summary.get("distance"))
    if distance_m is not None and distance_m <= 0:
        distance_m = None
    avg_speed = _float_or_none(summary.get("averageSpeed"))  # 米/秒
    if avg_speed is not None and avg_speed <= 0:
        avg_speed = None
    zones = [_int_or_none(summary.get(k)) for k in HR_ZONE_KEYS]
    has_zone = any(z is not None and z > 0 for z in zones)
    if distance_m is None and avg_speed is None and not has_zone:
        return None

    # 配速优先用 时长/距离 推算（与设备口径一致），无时长再退回平均速度
    pace: float | None = None
    if distance_m and duration_s:
        pace = duration_s / distance_m * 1000
    elif avg_speed:
        pace = 1000 / avg_speed

    return {
        "distance_m": round(distance_m, 1) if distance_m else None,
        "avg_pace_s_per_km": round(pace, 1) if pace else None,
        "avg_speed_kmh": round(avg_speed * 3.6, 1) if avg_speed else None,
        "hr_zone_s": zones if has_zone else None,
    }


def _detail_index(details: dict) -> dict[str, int]:
    """把 activityDetailMetrics 的 metricDescriptors 转成 键→下标。"""
    index: dict[str, int] = {}
    for desc in details.get("metricDescriptors") or []:
        if not isinstance(desc, dict):
            continue
        key, idx = desc.get("key"), desc.get("metricsIndex")
        if isinstance(key, str) and isinstance(idx, int):
            index[key] = idx
    return index


def _detail_column(details: dict, key: str) -> list[float | None]:
    """取出某个指标在逐点采样里的整列值；缺失样本记 None。"""
    idx = _detail_index(details).get(key)
    if idx is None:
        return []
    column: list[float | None] = []
    for sample in details.get("activityDetailMetrics") or []:
        metrics = sample.get("metrics") if isinstance(sample, dict) else None
        if not isinstance(metrics, list) or idx >= len(metrics):
            column.append(None)
            continue
        value = _float_or_none(metrics[idx])
        column.append(value)
    return column


def _cadence_from(
    summary: dict, details: dict | None
) -> tuple[float | None, float | None]:
    """返回 (平均步频, 最大步频)，统一为双脚步频 spm。

    佳明 summary 的 averageRunningCadenceInStepsPerMinute 是单脚口径，
    maxRunningCadenceInStepsPerMinute 是双脚口径；明细里的 directDoubleCadence
    同样是双脚，优先用它算平均，避免渲染出「平均步频 63」这种误导值。
    """
    avg: float | None = None
    if isinstance(details, dict):
        values = [
            v for v in _detail_column(details, "directDoubleCadence")
            if v is not None and 0 < v < 300
        ]
        if values:
            avg = sum(values) / len(values)
    if avg is None:
        single = _float_or_none(summary.get("averageRunningCadenceInStepsPerMinute"))
        if single and single > 0:
            avg = single * 2 if single < 120 else single
    peak = _float_or_none(summary.get("maxRunningCadenceInStepsPerMinute"))
    if peak is None:
        peak = _float_or_none(summary.get("maxDoubleCadence"))
    return (
        round(avg, 1) if avg else None,
        round(peak, 1) if peak else None,
    )


def _cardio_splits_from_details(details: dict | None) -> dict | None:
    """用逐点明细（时间戳 + 累计距离）算前后半程配速与心率。

    佳明 details 里 directTimestamp(ms) 与 sumDistance(m) 是累计值，
    按时间中点插值取半程距离，即可判断起步是否过快、后半程是否掉速；
    心率同理。样本不足或距离不增长时返回 None。
    """
    if not isinstance(details, dict):
        return None
    index = _detail_index(details)
    t_idx, d_idx = index.get("directTimestamp"), index.get("sumDistance")
    if t_idx is None or d_idx is None:
        return None
    h_idx = index.get("directHeartRate")
    points: list[tuple[float, float, float | None]] = []
    for sample in details.get("activityDetailMetrics") or []:
        metrics = sample.get("metrics") if isinstance(sample, dict) else None
        if not isinstance(metrics, list) or len(metrics) <= max(t_idx, d_idx):
            continue
        timestamp, distance = _float_or_none(metrics[t_idx]), _float_or_none(metrics[d_idx])
        if timestamp is None or distance is None:
            continue
        hr = _float_or_none(metrics[h_idx]) if h_idx is not None and h_idx < len(metrics) else None
        points.append((timestamp, distance, hr))
    if len(points) < 10:
        return None
    points.sort(key=lambda p: p[0])
    t0, d0, _ = points[0]
    t1, d1, _ = points[-1]
    if t1 - t0 < 60_000 or d1 - d0 <= 0:
        return None

    mid_t = (t0 + t1) / 2
    d_mid: float | None = None
    for prev, cur in zip(points, points[1:]):
        if prev[0] <= mid_t <= cur[0]:
            span = cur[0] - prev[0]
            ratio = (mid_t - prev[0]) / span if span else 0.0
            d_mid = prev[1] + (cur[1] - prev[1]) * ratio
            break
    if d_mid is None:
        return None

    first_speed = (d_mid - d0) / ((mid_t - t0) / 1000)
    second_speed = (d1 - d_mid) / ((t1 - mid_t) / 1000)
    if first_speed <= 0 or second_speed <= 0:
        return None

    def _avg_hr(start: float, end: float) -> float | None:
        values = [p[2] for p in points if p[2] and start <= p[0] < end]
        return round(sum(values) / len(values), 1) if values else None

    return {
        "first_half_pace_s_per_km": round(1000 / first_speed, 1),
        "second_half_pace_s_per_km": round(1000 / second_speed, 1),
        "first_half_hr": _avg_hr(t0, mid_t),
        "second_half_hr": _avg_hr(mid_t, t1 + 1),
    }


def query_cardio_metrics(session: Session, workout: Workout) -> dict | None:
    """读取 workout 关联佳明活动的原始数据，返回有氧指标。

    优先汇总（距离/速度/心率分区/步频），有逐点明细时再算前后半程配速
    与半程心率。无关联活动、无原始数据或任何有氧字段都没有时返回 None，
    调用方据此保持 prompt 与改造前逐字节一致。
    """
    if workout.garmin_activity_id is None:
        return None
    row = session.get(GarminActivity, workout.garmin_activity_id)
    if row is None or not row.raw_json:
        return None
    try:
        payload = json.loads(row.raw_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None

    summary = payload.get("summary") or {}
    details = payload.get("details")
    metrics = _cardio_metrics_from_summary(summary, workout.duration_s)
    avg_cadence, max_cadence = _cadence_from(summary, details)
    splits = _cardio_splits_from_details(details)
    if metrics is None and avg_cadence is None and splits is None:
        return None

    result = dict(metrics or {
        "distance_m": None,
        "avg_pace_s_per_km": None,
        "avg_speed_kmh": None,
        "hr_zone_s": None,
    })
    result["avg_cadence_spm"] = avg_cadence
    result["max_cadence_spm"] = max_cadence
    result["has_details"] = bool(
        isinstance(details, dict) and details.get("activityDetailMetrics")
    )
    result.update(splits or {
        "first_half_pace_s_per_km": None,
        "second_half_pace_s_per_km": None,
        "first_half_hr": None,
        "second_half_hr": None,
    })
    return result


def _extract_sleep_seconds(sleep_data: dict | None) -> tuple[int | None, int | None]:
    """从佳明 sleep_json 提取总睡眠秒数与深睡秒数，容忍多种字段名。"""
    if not isinstance(sleep_data, dict):
        return None, None
    dto = sleep_data.get("dailySleepDTO") or sleep_data
    total = dto.get("sleepTimeInSeconds") or dto.get("totalSleepTimeInSeconds")
    deep = dto.get("deepSleepSeconds") or dto.get("deepSleepSecondsInWaves")
    return _int_or_none(total), _int_or_none(deep)


def query_movement_history(
    session: Session,
    movement_name: str,
    current_date: date,
    *,
    weeks: int = 4,
    limit: int = 3,
    exetype: str | None = None,
) -> dict:
    """查询近 N 周某动作的历史摘要（最近几次 + PR）。

    V4-2 F2：按 exetype 分组统计，默认（exetype=None）仅匹配 exetype 为空/缺失
    的普通动作；传 "help"/"plus_weight" 匹配对应组。help/plus_weight 组会在
    recent 明细写入 effective_load（体重 ∓ best_weight，无体重记录时为 None）。

    返回：
        {
            "exetype": 归一化后的 exetype（"" / "help" / "plus_weight"），
            "count": 出现次数,
            "pr_weight": 最大重量（kg，浮点数）,
            "recent": [
                {"date": "YYYY-MM-DD", "best_weight": float, "best_reps": int,
                 "total_volume": float, "sets_count": int,
                 "effective_load": float|None},
                ...
            ]
        }
    """
    start = current_date - timedelta(weeks=weeks)
    end = current_date - timedelta(days=1)
    rows = (
        session.query(Workout)
        .filter(
            Workout.date >= start,
            Workout.date <= end,
            Workout.movements_json.isnot(None),
            Workout.deleted_at.is_(None),
        )
        .order_by(Workout.date.desc())
        .all()
    )

    target_exetype = _normalize_exetype(exetype) if exetype is not None else ""
    recent: list[dict] = []
    pr_weight: float = 0.0
    count = 0
    for w in rows:
        movements = _parse_movements(w)
        for mv in movements:
            if (mv.get("name") or "").strip() != movement_name:
                continue
            if _normalize_exetype(mv.get("exetype")) != target_exetype:
                continue
            sets = mv.get("sets") or []
            if not sets:
                continue
            count += 1
            best_weight = 0.0
            best_reps = 0
            total_volume = 0.0
            valid_sets = 0
            for s in sets:
                weight = _float_or_none(s.get("weight")) or 0.0
                reps = _int_or_none(s.get("reps")) or 0
                if weight <= 0 and reps <= 0:
                    continue
                valid_sets += 1
                total_volume += weight * reps
                if weight > best_weight or (weight == best_weight and reps > best_reps):
                    best_weight = weight
                    best_reps = reps
                if weight > pr_weight:
                    pr_weight = weight
            if valid_sets:
                effective_load: float | None = None
                if target_exetype in ("help", "plus_weight"):
                    bw = query_body_weight(session, w.date)
                    if bw is not None:
                        delta = bw - best_weight if target_exetype == "help" else bw + best_weight
                        effective_load = round(delta, 1)
                recent.append(
                    {
                        "date": w.date.isoformat(),
                        "best_weight": round(best_weight, 2),
                        "best_reps": best_reps,
                        "total_volume": round(total_volume, 2),
                        "sets_count": valid_sets,
                        "effective_load": effective_load,
                    }
                )
            break  # 同一个 workout 中同名动作只计一次

    recent = sorted(recent, key=lambda x: x["date"], reverse=True)[:limit]
    return {
        "exetype": target_exetype,
        "count": count,
        "pr_weight": round(pr_weight, 2) if pr_weight > 0 else None,
        "recent": recent,
    }


def query_activity_history(
    session: Session,
    activity_type: str,
    current_date: date,
    *,
    weeks: int = 4,
    limit: int = 3,
) -> dict:
    """V4-1 F1：查询近 N 周同类活动历史（garmin_only 但 tags 非空时使用）。

    时间窗口与 query_movement_history 完全一致：含 start 日、止于 current_date-1，
    过滤 deleted_at.is_(None)；按 Workout.tags 精确匹配，按日期倒序。
    返回结构（键名固定，供 prompt 与测试断言）：
        {
            "count": int,
            "avg_duration_s": int | None,
            "avg_hr": int | None,
            "avg_distance_m": float | None,        # V4-11，仅有关联佳明距离时有值
            "avg_pace_s_per_km": float | None,     # V4-11
            "recent": [
                {"date": "YYYY-MM-DD", "duration_s": int|None,
                 "avg_hr": int|None, "max_hr": int|None, "calories": int|None,
                 "distance_m": float|None, "avg_pace_s_per_km": float|None},
                ...
            ],
        }
    """
    start = current_date - timedelta(weeks=weeks)
    end = current_date - timedelta(days=1)
    rows = (
        session.query(Workout)
        .filter(
            Workout.date >= start,
            Workout.date <= end,
            Workout.tags == activity_type,
            Workout.deleted_at.is_(None),
        )
        .order_by(Workout.date.desc(), Workout.id.desc())
        .all()
    )

    duration_values: list[int] = []
    hr_values: list[int] = []
    distance_values: list[float] = []
    pace_values: list[float] = []
    recent: list[dict] = []
    for w in rows:
        if w.duration_s is not None:
            duration_values.append(w.duration_s)
        if w.avg_hr is not None:
            hr_values.append(w.avg_hr)
        # V4-11：有氧距离/配速不在融合表落列，按需回读佳明原始 summary
        cardio = query_cardio_metrics(session, w) or {}
        if cardio.get("distance_m"):
            distance_values.append(cardio["distance_m"])
        if cardio.get("avg_pace_s_per_km"):
            pace_values.append(cardio["avg_pace_s_per_km"])
        recent.append(
            {
                "date": w.date.isoformat(),
                "duration_s": w.duration_s,
                "avg_hr": w.avg_hr,
                "max_hr": w.max_hr,
                "calories": w.calories,
                "distance_m": cardio.get("distance_m"),
                "avg_pace_s_per_km": cardio.get("avg_pace_s_per_km"),
            }
        )

    return {
        "count": len(rows),
        "avg_duration_s": (
            int(sum(duration_values) / len(duration_values)) if duration_values else None
        ),
        "avg_hr": (
            int(sum(hr_values) / len(hr_values)) if hr_values else None
        ),
        "avg_distance_m": (
            round(sum(distance_values) / len(distance_values), 1)
            if distance_values
            else None
        ),
        "avg_pace_s_per_km": (
            round(sum(pace_values) / len(pace_values), 1) if pace_values else None
        ),
        "recent": recent[:limit],
    }


def query_recovery_summary(
    session: Session,
    current_date: date,
    *,
    days: int = 7,
) -> dict:
    """汇总近 N 天睡眠/HRV/身体电量/压力/静息心率/体重趋势。

    训练准备度当前未接入，故在返回中显式标注为 None，prompt 中说明缺失。
    """
    start = current_date - timedelta(days=days - 1)
    rows = (
        session.query(GarminDaily)
        .filter(GarminDaily.date >= start, GarminDaily.date <= current_date)
        .order_by(GarminDaily.date.desc())
        .all()
    )

    sleep_hours: list[float] = []
    deep_ratios: list[float] = []
    hrv_statuses: list[str] = []
    body_battery_high: list[int] = []
    body_battery_low: list[int] = []
    resting_hrs: list[int] = []
    stress_avgs: list[int] = []

    for row in rows:
        sleep_json = _parse_json(row.sleep_json)
        total_s, deep_s = _extract_sleep_seconds(sleep_json)
        if total_s and total_s > 0:
            sleep_hours.append(total_s / 3600)
            if deep_s and deep_s > 0:
                deep_ratios.append(deep_s / total_s)
        if row.hrv_status:
            hrv_statuses.append(row.hrv_status)
        if row.body_battery_high is not None:
            body_battery_high.append(row.body_battery_high)
        if row.body_battery_low is not None:
            body_battery_low.append(row.body_battery_low)
        if row.resting_hr is not None:
            resting_hrs.append(row.resting_hr)
        if row.stress_avg is not None:
            stress_avgs.append(row.stress_avg)

    # 近 4 周体重趋势（纳入 AI 上下文，US-12 AC6）
    weight_start = current_date - timedelta(weeks=4)
    weight_rows = (
        session.query(BodyMetric)
        .filter(
            BodyMetric.date >= weight_start,
            BodyMetric.date <= current_date,
            BodyMetric.type == "weight",
        )
        .order_by(BodyMetric.date.desc())
        .limit(7)
        .all()
    )
    weights = [
        {"date": r.date.isoformat(), "value": round(r.value, 2)}
        for r in weight_rows
    ]

    def avg(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 2) if values else None

    return {
        "days_count": len(rows),
        "avg_sleep_hours": avg(sleep_hours),
        "avg_deep_ratio": avg(deep_ratios),
        "hrv_status": hrv_statuses[0] if hrv_statuses else None,
        "hrv_status_list": hrv_statuses,
        "body_battery_high": avg(body_battery_high),
        "body_battery_low": avg(body_battery_low),
        "resting_hr": avg(resting_hrs),
        "stress_avg": avg(stress_avgs),
        "weight_trend": weights,
        "training_readiness": None,  # 当前 GarminDaily 未收录该字段
    }


def build_session_review_prompt(
    workout: dict,
    history: dict[str, dict],
    recovery: dict,
    activity_history: dict | None = None,
    *,
    feedback: list[str] | None = None,
    set_hr: list[dict] | None = None,
    memory_section: str = "",
) -> list[dict]:
    """纯函数：组装单次训练点评 prompt。

    输出固定四节 Markdown 要求：完成质量 / 与历史对比 / 恢复评估 / 注意事项。
    新增 activity_history（可选）：当 workout 无 movements 且传入了同类活动历史时，
    「近4周同动作历史」整段替换为「近4周同类活动历史」段。
    V4-5 F3：feedback 非空时在历史段之后、恢复数据段之前插入「用户反馈」段，
    并在 system 末追加附加要求；feedback 为空/None 时输出与原版逐字节一致。
    V4-9 F4：set_hr 非空时在「## 动作组次」段之后、历史段之前插入「## 逐组心率」
    摘要段（每动作：组心率均值/峰值/组后30s恢复序列），供 AI 分析组间强度衰减与
    恢复；set_hr 为空/None 时输出与原版逐字节一致（同样遵守 V4-5 feedback 惯例）。
    V5-2：memory_section 非空时追加到 user 段末尾；空/None 时输出与原版逐字节一致。
    """
    movements = workout.get("movements") or []
    lines: list[str] = []
    lines.append(f"# 本次训练（{workout.get('date') or '未知日期'}）")
    if workout.get("title"):
        lines.append(f"标题：{workout['title']}")
    tags = workout.get("tags")
    if tags:
        lines.append(f"活动类型：{activity_type_zh(tags)}")
    lines.append(
        f"时长：{_format_duration(workout.get('duration_s'))} | "
        f"热量：{workout.get('calories') or '-'} 千卡 | "
        f"平均心率：{workout.get('avg_hr') or '-'} bpm | "
        f"最大心率：{workout.get('max_hr') or '-'} bpm"
    )

    # V4-11：有氧距离/配速/心率分区（佳明 summary 回读，无数据时整段不输出）
    cardio = workout.get("cardio") or {}
    if cardio:
        cardio_parts: list[str] = []
        if cardio.get("distance_m"):
            cardio_parts.append(f"距离：{_format_distance(cardio['distance_m'])}")
        if (
            cardio.get("avg_pace_s_per_km")
            and (workout.get("tags") or "") in PACE_ACTIVITY_TYPES
        ):
            cardio_parts.append(
                f"平均配速：{_format_pace(cardio['avg_pace_s_per_km'])}"
            )
        elif cardio.get("avg_speed_kmh"):
            cardio_parts.append(f"平均速度：{cardio['avg_speed_kmh']} km/h")
        if cardio_parts:
            lines.append(" | ".join(cardio_parts))
        zones = cardio.get("hr_zone_s") or []
        zone_parts = [
            f"Z{i + 1} {_format_clock(sec)}"
            for i, sec in enumerate(zones)
            if sec is not None and sec > 0
        ]
        if zone_parts:
            lines.append("心率区间（佳明实测）：" + " | ".join(zone_parts))
        # V4-12：步频与前后半程对比（明细缺失时如实说明，避免 Model 臆测）
        if cardio.get("avg_cadence_spm"):
            cadence_text = f"步频：{cardio['avg_cadence_spm']:.0f} spm"
            if cardio.get("max_cadence_spm"):
                cadence_text += f"（最高 {cardio['max_cadence_spm']:.0f}）"
            lines.append(cadence_text)
        first_pace = cardio.get("first_half_pace_s_per_km")
        second_pace = cardio.get("second_half_pace_s_per_km")
        if first_pace and second_pace:
            first_hr = cardio.get("first_half_hr")
            second_hr = cardio.get("second_half_hr")
            if (workout.get("tags") or "") in PACE_ACTIVITY_TYPES:
                label = "分段配速"
                first_text, second_text = _format_pace(first_pace), _format_pace(second_pace)
            else:
                label = "分段速度"
                first_text = f"{3600 / first_pace:.1f} km/h"
                second_text = f"{3600 / second_pace:.1f} km/h"
            segment = f"{label}：前半程 {first_text}"
            if first_hr:
                segment += f"（心率 {first_hr:.0f}）"
            segment += f" → 后半程 {second_text}"
            if second_hr:
                segment += f"（心率 {second_hr:.0f}）"
            diff = (second_pace - first_pace) / first_pace * 100
            segment += f"，后半程{'慢' if diff > 0 else '快'} {abs(diff):.1f}%"
            lines.append(segment)
            lines.append(
                "（请结合前后半程变化判断是否起步过快、后半程掉速或心率漂移）"
            )
        if cardio.get("distance_m") and not cardio.get("has_details"):
            lines.append("逐点明细：无（仅有汇总），无法计算后半程配速与步频漂移")

    lines.append("")
    lines.append("## 动作组次")
    if movements:
        body_weight = workout.get("body_weight")
        for mv in movements:
            sets = mv.get("sets") or []
            lines.append(f"- {mv.get('name') or '未命名动作'}：共 {len(sets)} 组")
            exetype = _normalize_exetype(mv.get("exetype"))
            for i, s in enumerate(sets, 1):
                weight = s.get("weight")
                unit = s.get("unit") or "kg"
                reps = s.get("reps")
                rpe = s.get("rpe")
                done = s.get("done")
                part = f"  - 第{i}组："
                if weight is not None and reps is not None:
                    # V4-2 F2：exetype 语义前缀 + 有效负荷折算
                    # 仅作用于 weight+reps 都有分支；reps-only/数据缺失保持原样
                    base = f"{weight}{unit} × {reps}"
                    weight_num = _float_or_none(weight)
                    if exetype == "help":
                        semantic = f"辅助 {base}"
                        if body_weight is not None and weight_num is not None:
                            part += f"{semantic}（有效负荷 {round(body_weight - weight_num, 1)}kg）"
                        else:
                            part += semantic
                    elif exetype == "plus_weight":
                        semantic = f"负重 +{base}"
                        if body_weight is not None and weight_num is not None:
                            part += f"{semantic}（有效负荷 {round(body_weight + weight_num, 1)}kg）"
                        else:
                            part += semantic
                    else:
                        part += base
                elif reps is not None:
                    part += f"{reps} 次"
                else:
                    part += "数据缺失"
                if rpe is not None:
                    part += f"（RPE {rpe}）"
                if done is False:
                    part += "【未完成】"
                lines.append(part)
    else:
        if cardio:
            lines.append(
                "- 本次为有氧活动，无组次数据（强度以距离、配速与心率区间衡量）"
            )
        else:
            lines.append("- 无动作数据")

    # V4-9 F4：逐组心率摘要段（有数据才注入；None/空 → 输出与原版逐字节一致）
    if set_hr and movements:
        by_movement: dict[str, list[dict]] = {}
        for r in set_hr:
            by_movement.setdefault(r.get("movement_name"), []).append(r)
        seg: list[str] = []
        for mv in movements:
            rows = by_movement.get(mv.get("name"))
            if not rows:
                continue
            rows = sorted(rows, key=lambda r: r.get("set_index") or 0)

            def _seq(key, _rows=rows):
                return " → ".join(
                    str(r.get(key)) if r.get(key) is not None else "-" for r in _rows
                )

            seg.append(f"- {mv.get('name')}：")
            seg.append(f"  - 组中心率均值：{_seq('hr_avg')} bpm")
            seg.append(f"  - 组中心率峰值：{_seq('hr_max')} bpm")
            if any(r.get("hr_recovery_30s") is not None for r in rows):
                seg.append(f"  - 组后30秒恢复心率：{_seq('hr_recovery_30s')} bpm")
            low = [r.get("set_index") for r in rows if r.get("confidence") == "low"]
            if low:
                seg.append(
                    f"  - 注：第 {'、'.join(str(i) for i in low)} 组为低置信匹配"
                    "（佳明动作识别与训记不一致），数据仅供参考"
                )
        if seg:
            lines.append("")
            lines.append("## 逐组心率（佳明实测，供分析组间强度变化与恢复）")
            lines.extend(seg)

    lines.append("")
    if not movements and activity_history is not None:
        # V4-1 F1：garmin_only 且 tags 非空时，整段替换为同类活动历史
        zh_name = activity_type_zh(workout.get("tags"))
        lines.append(
            f"# 近4周同类活动（{zh_name}）历史（截至 {workout.get('date') or '今日'}）"
        )
        if activity_history.get("count", 0) == 0:
            lines.append("- 近4周无同类活动记录")
        else:
            lines.append(f"- 出现次数：{activity_history['count']}")
            avg_dur = activity_history.get("avg_duration_s")
            avg_hr = activity_history.get("avg_hr")
            if avg_dur is not None and avg_hr is not None:
                lines.append(
                    f"- 平均时长：{_format_duration(avg_dur)} | "
                    f"平均心率：{avg_hr} bpm"
                )
            avg_distance = activity_history.get("avg_distance_m")
            if avg_distance:
                dist_line = f"- 平均距离：{_format_distance(avg_distance)}"
                avg_pace = activity_history.get("avg_pace_s_per_km")
                if avg_pace:
                    dist_line += f" | 平均配速：{_format_pace(avg_pace)}"
                lines.append(dist_line)
            recent = activity_history.get("recent") or []
            if recent:
                lines.append("- 最近记录：")
                for r in recent:
                    parts: list[str] = []
                    if r.get("distance_m"):
                        parts.append(f"距离 {_format_distance(r['distance_m'])}")
                    if r.get("duration_s") is not None:
                        parts.append(f"时长 {_format_duration(r['duration_s'])}")
                    if r.get("avg_hr") is not None:
                        parts.append(f"平均心率 {r['avg_hr']} bpm")
                    if r.get("max_hr") is not None:
                        parts.append(f"最大心率 {r['max_hr']} bpm")
                    if r.get("calories") is not None:
                        parts.append(f"热量 {r['calories']} 千卡")
                    lines.append(f"  - {r['date']}：{'，'.join(parts)}")
    else:
        lines.append(f"# 近4周同动作历史（截至 {workout.get('date') or '今日'}）")
        if history:
            for name, hist in history.items():
                lines.append(f"## {name}")
                lines.append(f"- 出现次数：{hist['count']}")
                # V4-2 F2：PR 行按 exetype 改写文案（普通组保持原样）
                if hist.get("pr_weight") is not None:
                    hist_exetype = _normalize_exetype(hist.get("exetype"))
                    if hist_exetype == "help":
                        lines.append(
                            f"- 最大辅助重量：{hist['pr_weight']} kg"
                            "（辅助重量越大越省力，勿与负重直接比较）"
                        )
                    elif hist_exetype == "plus_weight":
                        lines.append(f"- 个人纪录（PR）负重：+{hist['pr_weight']} kg")
                    else:
                        lines.append(f"- 个人纪录（PR）重量：{hist['pr_weight']} kg")
                recent = hist.get("recent") or []
                if recent:
                    lines.append("- 最近记录：")
                    for r in recent:
                        # V4-2 F2：recent 行按 exetype 加语义前缀 + 有效负荷
                        hist_exetype = _normalize_exetype(hist.get("exetype"))
                        if hist_exetype == "help":
                            best_part = f"最佳 辅助 {r['best_weight']}kg × {r['best_reps']}"
                        elif hist_exetype == "plus_weight":
                            best_part = f"最佳 负重 +{r['best_weight']}kg × {r['best_reps']}"
                        else:
                            best_part = f"最佳 {r['best_weight']}kg × {r['best_reps']}"
                        line = (
                            f"  - {r['date']}：{best_part}，"
                            f"总容量 {r['total_volume']}kg，{r['sets_count']} 组"
                        )
                        eff = r.get("effective_load")
                        if hist_exetype in ("help", "plus_weight") and eff is not None:
                            line += f"（有效负荷 {eff}kg）"
                        lines.append(line)
                else:
                    lines.append("- 近4周无该动作记录")
        else:
            lines.append("近4周无同动作历史数据。")

    # V4-5 F3：用户反馈段（来自本次训练后的追问对话，调用方已按"用户：/教练："格式化）
    if feedback:
        lines.append("")
        lines.append("# 用户反馈（来自本次训练后的讨论，请结合进点评/建议）")
        for line in feedback:
            lines.append(f"- {line}")

    lines.append("")
    lines.append("# 近7天恢复数据")
    if recovery.get("days_count", 0) > 0:
        if recovery.get("avg_sleep_hours") is not None:
            lines.append(f"- 平均睡眠时长：{recovery['avg_sleep_hours']} 小时")
        if recovery.get("avg_deep_ratio") is not None:
            lines.append(f"- 平均深睡比例：{round(recovery['avg_deep_ratio'] * 100, 1)}%")
        if recovery.get("hrv_status"):
            lines.append(f"- HRV 状态：{recovery['hrv_status']}")
        if recovery.get("body_battery_high") is not None and recovery.get("body_battery_low") is not None:
            lines.append(
                f"- 身体电量：高 {recovery['body_battery_high']} / 低 {recovery['body_battery_low']}"
            )
        if recovery.get("resting_hr") is not None:
            lines.append(f"- 平均静息心率：{recovery['resting_hr']} bpm")
        if recovery.get("stress_avg") is not None:
            lines.append(f"- 平均压力：{recovery['stress_avg']}")
    else:
        lines.append("- 近7天无恢复数据")

    if recovery.get("weight_trend"):
        lines.append("- 近4周体重趋势（kg）：")
        for item in recovery["weight_trend"]:
            lines.append(f"  - {item['date']}：{item['value']} kg")
    else:
        lines.append("- 近4周无体重记录")

    if recovery.get("training_readiness") is None:
        lines.append("- 训练准备度：当前未接入该数据源，将结合睡眠/HRV/身体电量综合评估")

    # V5-2：长期记忆段追加到 user 末尾（空/None 时不改动，保持逐字节一致）
    if memory_section:
        lines.append("")
        lines.append(memory_section)

    system = (
        "你是一位资深力量训练教练。请根据用户本次训练、近4周同动作历史、"
        "近7天睡眠/HRV/身体电量/压力/静息心率/体重趋势，撰写单次训练点评。"
        "输出为 Markdown，正文必须且只能包含以下四节（按顺序）：\n"
        "\n".join(f"## {s}" for s in PROMPT_SECTIONS)
        + "\n每节需结合真实数据，给出具体、可执行的评价与建议。"
        "\n正文结束后，必须附加一个 ```json 围栏块，schema 为 session_review_v1，格式：\n"
        "```json\n"
        '{"schema":"session_review_v1","score":0-100整数,'
        '"subscores":{"completion":0-100,"intensity":0-100,"recovery_fit":0-100},'
        '"one_liner":"一句30字以内口语化点评（供分享海报用，禁 markdown 符号）"}\n'
        "```\n"
        "score 为本次训练综合评分；completion=完成度、intensity=强度合理性、"
        "recovery_fit=训练与恢复状态的匹配度。"
    )

    # V4-5 F3：注入用户反馈时附加约束（要求点评与反馈相符、不矛盾）
    if feedback:
        system += (
            "\n附加要求：用户反馈为训练者本人补充的第一手事实（如身体状态、临场情况），"
            "你的输出须与之相符，不得与之矛盾。"
        )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _resolve_provider(session: Session) -> str:
    """读取默认 provider；若 settings 未配置则回退 deepseek。"""
    try:
        return llm.get_default_provider(session)
    except Exception:
        return llm.DEFAULT_PROVIDER


def _training_feedback_lines(session: Session, workout_id: int) -> list[str]:
    """将训练者自述与设备测量显式区分。"""
    from app.models import WorkoutFeedback
    subjective = session.get(WorkoutFeedback, workout_id)
    if not subjective:
        return []
    parts = []
    if subjective.fatigue is not None:
        parts.append(f"疲劳 {subjective.fatigue}/5")
    if subjective.soreness is not None:
        parts.append(f"酸痛 {subjective.soreness}/5")
    if subjective.discomfort:
        parts.append(f"动作不适：{subjective.discomfort}")
    if subjective.note:
        parts.append(f"备注：{subjective.note}")
    return ["训练者主观反馈（非设备测量）：" + "；".join(parts)] if parts else []


def generate_session_review(
    session: Session,
    workout_id: int,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
    feedback: list[str] | None = None,
    purpose: str | None = None,
) -> AIReport:
    """为单个 workout 生成单次点评并落库 ai_report。

    chat_fn 用于测试注入；默认调用 adapters.llm.chat。
    feedback（V4-5 F3）：透传给 builder 用于在 user 段注入用户反馈；非空时
    prompt 会带「用户反馈」段与 system 附加要求。
    purpose（V4-5 fix1）：透传给 llm.chat 用于记账 llm_call 行；重生成场景
    传「session_review_regen:w{id}」使 _check_regen_limit 能真实计数。
    """
    workout = session.get(Workout, workout_id)
    if workout is None or workout.deleted_at is not None:
        raise ValueError(f"workout {workout_id} 不存在")

    feedback = [*(feedback or []), *_training_feedback_lines(session, workout_id)] or None

    movements = _parse_movements(workout)
    # V4-2 F2：按 (name, exetype) 分组查，避免辅助重量污染负重 PR
    history: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()
    for mv in movements:
        name = (mv.get("name") or "").strip()
        if not name:
            continue
        exetype = _normalize_exetype(mv.get("exetype"))
        if (name, exetype) in seen:
            continue
        seen.add((name, exetype))
        key = name if not exetype else f"{name}（{EXETYPE_ZH.get(exetype, exetype)}）"
        history[key] = query_movement_history(session, name, workout.date, exetype=exetype)

    # V4-1 F1：garmin_only 且 tags 非空时，查询同类活动历史注入 prompt
    activity_history: dict | None = None
    if not movements and workout.tags:
        activity_history = query_activity_history(session, workout.tags, workout.date)

    recovery = query_recovery_summary(session, workout.date)

    # V4-9 F4：查询逐组心率注入 prompt（仅有动作的训练；无行则不传，prompt 保持原样）
    set_hr_payload: list[dict] | None = None
    if movements:
        set_hr_rows = (
            session.query(WorkoutSetHr)
            .filter(WorkoutSetHr.workout_id == workout_id)
            .order_by(WorkoutSetHr.movement_name, WorkoutSetHr.set_index)
            .all()
        )
        if set_hr_rows:
            set_hr_payload = [
                {
                    "movement_name": r.movement_name,
                    "set_index": r.set_index,
                    "hr_avg": r.hr_avg,
                    "hr_max": r.hr_max,
                    "hr_min": r.hr_min,
                    "hr_recovery_30s": r.hr_recovery_30s,
                    "confidence": r.confidence,
                }
                for r in set_hr_rows
            ]

    # V4-2 F2：体重注入 workout dict，供 prompt 做有效负荷折算（缺省视为 None）
    body_weight = query_body_weight(session, workout.date)

    workout_dict = {
        "date": workout.date.isoformat(),
        "title": workout.title,
        "tags": workout.tags,
        "duration_s": workout.duration_s,
        "calories": workout.calories,
        "avg_hr": workout.avg_hr,
        "max_hr": workout.max_hr,
        "movements": movements,
        # V4-11：有氧活动的距离/配速/心率分区（无关联佳明数据时为 None）
        "cardio": query_cardio_metrics(session, workout),
        "body_weight": body_weight,
    }

    # V5-2 / V5-3：注入长期记忆段（含 l3 前 12 周统计）
    from app.services.memory_distill import compose_memory_section_for
    from app.services.longterm_stats import query_longterm_stats
    try:
        l3 = query_longterm_stats(session, workout.date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("V5-3 longterm_stats 失败，l3=None：%s", exc)
        l3 = None
    memory_section = compose_memory_section_for(
        session, workout_dict, "session_review", l3=l3,
    )

    messages = build_session_review_prompt(
        workout_dict, history, recovery,
        activity_history=activity_history, feedback=feedback,
        set_hr=set_hr_payload,
        memory_section=memory_section,
    )

    if chat_fn is None:
        chat_fn = lambda msgs: llm.chat(  # noqa: E731
            msgs, session=session, purpose=purpose or "session_review"
        )

    # V3-4：正文后须附 session_review_v1 评分 JSON 块；解析失败重试 1 次，
    # 仍失败则降级为仅落 markdown 正文（score 置 null，不阻断）。
    content = ""
    prompt_tokens = 0
    completion_tokens = 0
    reported_cost: float | None = None
    parsed: dict | None = None
    for attempt in range(2):
        result = chat_fn(messages)
        content = result.get("content", "")
        prompt_tokens += result.get("prompt_tokens") or 0
        completion_tokens += result.get("completion_tokens") or 0
        if result.get("cost_estimate") is not None:
            reported_cost = (reported_cost or 0.0) + result["cost_estimate"]
        try:
            parsed = parse_session_review(content)
            break
        except SessionReviewParseError:
            if attempt == 0:
                messages = messages + [
                    {
                        "role": "user",
                        "content": (
                            "上次输出缺少合法的 session_review_v1 JSON 围栏块，"
                            "请原样输出四节正文，并在结尾补上格式正确的 ```json 评分块。"
                        ),
                    }
                ]

    provider = _resolve_provider(session)
    model = result.get("model") or llm.get_selected_model(session, provider)
    cost = reported_cost if reported_cost is not None else llm.compute_cost(
        provider, prompt_tokens, completion_tokens, model=model,
    )

    report = AIReport(
        type="session_review",
        workout_id=workout.id,
        period_start=workout.date,
        period_end=workout.date,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_estimate=round(cost, 6),
        content_md=parsed["markdown"] if parsed else content,
        score=parsed["score"] if parsed else None,
        one_liner=parsed["one_liner"] if parsed else None,
        subscores_json=(
            json.dumps(parsed["subscores"], ensure_ascii=False) if parsed else None
        ),
    )
    session.add(report)
    session.commit()
    return report


def run_daily_reviews(
    session: Session,
    day: date | str,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> dict:
    """为某日全部 workout 生成单次点评。

    返回 summary：{"date", "generated", "skipped", "reports": [id, ...]}。
    """
    day_date = date.fromisoformat(day) if isinstance(day, str) else day
    workouts = (
        session.query(Workout)
        .filter(Workout.date == day_date, Workout.deleted_at.is_(None))
        .order_by(Workout.id)
        .all()
    )

    reports: list[int] = []
    skipped = 0
    for w in workouts:
        # 幂等：同日同 workout 已存在 session_review 则跳过
        existing = session.scalars(
            select(AIReport).where(
                AIReport.workout_id == w.id,
                AIReport.type == "session_review",
                AIReport.period_start == day_date,
            )
        ).first()
        if existing:
            skipped += 1
            continue
        report = generate_session_review(session, w.id, chat_fn=chat_fn)
        reports.append(report.id)

    return {
        "date": day_date.isoformat(),
        "generated": len(reports),
        "skipped": skipped,
        "reports": reports,
    }


def regenerate_session_reviews(
    session: Session,
    day: date | str,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> dict:
    """V3-4：删除某日全部旧 session_review 后重新生成（复用 V2-7b 删旧重生成逻辑）。

    仅清理 session_review，不动 next_advice / weekly / monthly 等其他类型。
    """
    day_date = date.fromisoformat(day) if isinstance(day, str) else day
    session.query(AIReport).filter(
        AIReport.type == "session_review",
        AIReport.period_start == day_date,
    ).delete(synchronize_session=False)
    session.commit()
    return run_daily_reviews(session, day_date, chat_fn=chat_fn)


# =====================================================================
# V4-5 F3：对话驱动重新生成（单 workout 粒度，注入追问对话作为反馈）
# =====================================================================

REGEN_FEEDBACK_WINDOW = 10  # 注入 prompt 的最近追问消息条数
REGEN_DAILY_LIMIT = 5       # 每 workout 每日重生成上限（按服务器本地日期）


class RegenerateLimitError(ValueError):
    """超过每 workout 每日重生成上限。"""


def _collect_feedback(session: Session, report: AIReport | None) -> list[str]:
    """从 report 的追问对话收集 feedback 行。

    report 为 None 时返回 []；否则取该报告 ReportChatMessage 最近
    REGEN_FEEDBACK_WINDOW 条（按 id 正序取尾部），按角色格式化为
    "用户：…" / "教练：…" 行。
    """
    if report is None:
        return []
    from app.models import ReportChatMessage

    rows = list(
        session.scalars(
            select(ReportChatMessage)
            .where(ReportChatMessage.report_id == report.id)
            .order_by(ReportChatMessage.id)
        )
    )
    if not rows:
        return []
    rows = rows[-REGEN_FEEDBACK_WINDOW:]
    role_label = {"user": "用户", "assistant": "教练"}
    lines: list[str] = []
    for msg in rows:
        label = role_label.get(msg.role, msg.role)
        content = (msg.content or "").strip()
        if not content:
            continue
        lines.append(f"{label}：{content}")
    return lines


def _check_regen_limit(session: Session, workout_id: int, report_type: str) -> None:
    """校验当日（服务器本地日期）该 workout 该 type 的重生成次数。

    V4-5 fix1：改统计 llm_call 表中 purpose == f"{report_type}_regen:w{workout_id}"
    且 created_at 落在 [当日 00:00, 次日 00:00)（本地）的行数。llm_call 行不随
    ai_report 删除而消失，且用量统计按 (provider, model) 分组、不按 purpose，故用
    专用 purpose 串记账无副作用——真实使用中每点一次重生成 +1，连点 5 次后第 6 次
    即触发护栏。行数 >= REGEN_DAILY_LIMIT 时抛 RegenerateLimitError
    （消息含「每日重生成上限 5 次」）。
    """
    # 通过模块属性读取，使测试对 models.local_now 的单点 monkeypatch
    # 同时影响 ORM 默认值与限流统计（直接 `from app.models import local_now`
    # 会在导入期绑定函数对象，patch 模块属性对这里不生效）。
    today_start = datetime.combine(models_module.local_now().date(), time.min)
    tomorrow_start = today_start + timedelta(days=1)
    purpose = f"{report_type}_regen:w{workout_id}"
    count = session.scalar(
        select(func.count(LLMCall.id)).where(
            LLMCall.purpose == purpose,
            LLMCall.created_at >= today_start,
            LLMCall.created_at < tomorrow_start,
        )
    ) or 0
    if count >= REGEN_DAILY_LIMIT:
        raise RegenerateLimitError(
            f"每日重生成上限 {REGEN_DAILY_LIMIT} 次，明天再来"
        )


def regenerate_session_review_with_feedback(
    session: Session,
    workout_id: int,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> AIReport:
    """单 workout 删旧重生成 session_review + 对话反馈注入。

    1. workout 不存在/已软删 → ValueError；
    2. _check_regen_limit(type='session_review')；
    3. 找该 workout 最新 session_review（created_at/id 倒序第一条），
       _collect_feedback 收集反馈；
    4. 删除该 workout 全部 session_review（仅该 type 且 workout_id 匹配）；
    5. 调 generate_session_review(session, workout_id, chat_fn=chat_fn,
       feedback=feedback) 落新报告并返回。
    """
    workout = session.get(Workout, workout_id)
    if workout is None or workout.deleted_at is not None:
        raise ValueError(f"workout {workout_id} 不存在")

    _check_regen_limit(session, workout_id, "session_review")

    latest = session.scalars(
        select(AIReport)
        .where(
            AIReport.workout_id == workout_id,
            AIReport.type == "session_review",
        )
        .order_by(AIReport.created_at.desc(), AIReport.id.desc())
    ).first()
    feedback = _collect_feedback(session, latest)

    session.query(AIReport).filter(
        AIReport.workout_id == workout_id,
        AIReport.type == "session_review",
    ).delete(synchronize_session="evaluate")
    session.commit()

    return generate_session_review(
        session, workout_id, chat_fn=chat_fn, feedback=feedback,
        purpose=f"session_review_regen:w{workout_id}",
    )


def regenerate_next_advice_with_feedback(
    session: Session,
    workout_id: int,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> AIReport | None:
    """单 workout 删旧重生成 next_advice + 对话反馈注入。

    1. workout 不存在/已软删 → ValueError；
    2. _check_regen_limit(type='next_advice')；
    3. 该 workout 当前无 next_advice 报告 → ValueError（API 层转 404）；
    4. 找该 workout 最新 next_advice 并 _collect_feedback；
    5. 删除该 workout 全部 next_advice；
    6. 调 generate_next_advice(session, workout_id, chat_fn=chat_fn,
       feedback=feedback)：无计划缓存返回 None（旧报告已删，由 API 层转 422）。
    """
    workout = session.get(Workout, workout_id)
    if workout is None or workout.deleted_at is not None:
        raise ValueError(f"workout {workout_id} 不存在")

    _check_regen_limit(session, workout_id, "next_advice")

    latest = session.scalars(
        select(AIReport)
        .where(
            AIReport.workout_id == workout_id,
            AIReport.type == "next_advice",
        )
        .order_by(AIReport.created_at.desc(), AIReport.id.desc())
    ).first()
    if latest is None:
        raise ValueError("该训练暂无下次建议")
    feedback = _collect_feedback(session, latest)

    session.query(AIReport).filter(
        AIReport.workout_id == workout_id,
        AIReport.type == "next_advice",
    ).delete(synchronize_session="evaluate")
    session.commit()

    return generate_next_advice(
        session, workout_id, chat_fn=chat_fn, feedback=feedback,
        purpose=f"next_advice_regen:w{workout_id}",
    )


# =====================================================================
# V3-4 session_review 评分块解析（schema session_review_v1）
# =====================================================================

SCORE_JSON_SCHEMA = "session_review_v1"
SCORE_SUBSCORE_KEYS = ("completion", "intensity", "recovery_fit")
ONE_LINER_MAX_LEN = 40


class SessionReviewParseError(ValueError):
    """session_review 评分 JSON 块解析/校验失败。"""


def _is_int_0_100(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100


def parse_session_review(content_md: str) -> dict:
    """从 AI 输出中提取并校验 session_review_v1 评分块。

    返回 {"markdown": 剔除评分块后的正文, "score", "subscores", "one_liner"}；
    校验失败抛 SessionReviewParseError（由调用方重试/降级）。
    """
    content = content_md or ""
    matches = list(_ADVICE_BLOCK_RE.finditer(content))
    if not matches:
        raise SessionReviewParseError("缺少 ```json 评分块")
    block = matches[-1]  # 取最后一个围栏块，防止正文引用示例 JSON 干扰
    try:
        data = json.loads(block.group(1))
    except json.JSONDecodeError as exc:
        raise SessionReviewParseError(f"评分块 JSON 非法：{exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCORE_JSON_SCHEMA:
        raise SessionReviewParseError("schema 不是 session_review_v1")
    if not _is_int_0_100(data.get("score")):
        raise SessionReviewParseError("score 须为 0-100 整数")
    sub = data.get("subscores")
    if not isinstance(sub, dict) or any(
        not _is_int_0_100(sub.get(k)) for k in SCORE_SUBSCORE_KEYS
    ):
        raise SessionReviewParseError(
            "subscores 须含 completion/intensity/recovery_fit 三个 0-100 整数"
        )
    one_liner = data.get("one_liner")
    if not isinstance(one_liner, str) or not one_liner.strip():
        raise SessionReviewParseError("one_liner 须为非空文本")
    one_liner = one_liner.strip()
    if len(one_liner) > ONE_LINER_MAX_LEN:
        raise SessionReviewParseError(f"one_liner 超过 {ONE_LINER_MAX_LEN} 字")
    markdown = (content[: block.start()] + content[block.end() :]).strip()
    return {
        "markdown": markdown,
        "score": data["score"],
        "subscores": {k: sub[k] for k in SCORE_SUBSCORE_KEYS},
        "one_liner": one_liner,
    }


# =====================================================================
# V1-4 下次训练建议（type='next_advice'）
# =====================================================================

ADVICE_JSON_SCHEMA = "next_advice_v1"
ADVICE_CATEGORIES = ("auto_writable", "manual")
_ADVICE_BLOCK_RE = re.compile(r"```json\s*\n(.*?)\n```", re.S)


class NextAdviceParseError(ValueError):
    """下次训练建议的结构化 JSON 解析/校验失败。"""


def parse_next_advice(content_md: str) -> dict:
    """从 AI 输出中提取并校验结构化建议 JSON 块。

    要求 content_md 内含一个 ```json 围栏块，schema 为 next_advice_v1，
    suggestions 中每条必须含：movement（标准动作名表内）/ category
    （auto_writable|manual）/ original / suggested / reason。
    任一校验失败抛 NextAdviceParseError（非法动作名一并拒绝）。
    """
    if not content_md:
        raise NextAdviceParseError("内容为空，缺少 JSON 建议块")
    match = _ADVICE_BLOCK_RE.search(content_md)
    if match is None:
        raise NextAdviceParseError("缺少 ```json 建议块")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise NextAdviceParseError(f"JSON 块解析失败: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != ADVICE_JSON_SCHEMA:
        raise NextAdviceParseError(f"schema 必须为 {ADVICE_JSON_SCHEMA}")
    suggestions = data.get("suggestions")
    if not isinstance(suggestions, list):
        raise NextAdviceParseError("suggestions 必须为数组")

    valid_names = set(load_movement_names())
    for i, s in enumerate(suggestions):
        if not isinstance(s, dict):
            raise NextAdviceParseError(f"第 {i + 1} 条建议不是对象")
        movement = s.get("movement")
        if not isinstance(movement, str) or movement.strip() not in valid_names:
            raise NextAdviceParseError(f"第 {i + 1} 条建议动作名非法: {movement!r}")
        if s.get("category") not in ADVICE_CATEGORIES:
            raise NextAdviceParseError(
                f"第 {i + 1} 条建议 category 非法: {s.get('category')!r}"
            )
        for field in ("original", "suggested"):
            if not isinstance(s.get(field), dict):
                raise NextAdviceParseError(f"第 {i + 1} 条建议缺少 {field} 对象")
        if not isinstance(s.get("reason"), str) or not s["reason"].strip():
            raise NextAdviceParseError(f"第 {i + 1} 条建议缺少 reason")
    return data


def classify_suggestions(data: dict) -> dict:
    """把已校验的建议数据分为「可自动写回」与「需手动调整」两类。"""
    grouped = {category: [] for category in ADVICE_CATEGORIES}
    for s in data.get("suggestions") or []:
        category = s.get("category")
        if category in grouped:
            grouped[category].append(s)
    return grouped


def query_next_plan_day(
    session: Session,
    current_date: date,
    *,
    days_ahead: int = 30,
) -> dict | None:
    """从训记官方计划缓存中找下一次训练日（未来 days_ahead 天内、movements 非空）。

    只读本地 xunji_plan 缓存，不发起网络请求（缓存由 sync_plan_cache 每日刷新）。
    返回 {"plan_ref", "plan_name", "date", "movements"} 或 None。
    """
    horizon = current_date + timedelta(days=days_ahead)
    rows = (
        session.query(XunjiPlan)
        .filter(
            XunjiPlan.plan_json.isnot(None),
            XunjiPlan.date_from.isnot(None),
            XunjiPlan.date_to.isnot(None),
            XunjiPlan.date_from <= horizon,
            XunjiPlan.date_to >= current_date,
        )
        .all()
    )
    best: dict | None = None
    for row in rows:
        data = _parse_json(row.plan_json)
        if not isinstance(data, dict):
            continue
        plan_name = (data.get("plan") or {}).get("name") or (data.get("plan") or {}).get("title")
        for day in data.get("days") or []:
            # 真实 get 响应用 datestr + workout.movements；旧结构用 date + movements
            day_str = day.get("date") or day.get("datestr")
            movements = day.get("movements") or (day.get("workout") or {}).get("movements") or []
            if not day_str or not movements:
                continue
            try:
                day_date = date.fromisoformat(day_str)
            except (ValueError, TypeError):
                continue
            if day_date <= current_date or day_date > horizon:
                continue
            if best is None or day_str < best["date"]:
                best = {
                    "plan_ref": row.plan_ref,
                    "plan_name": plan_name,
                    "date": day_str,
                    "movements": [_normalize_plan_movement(mv) for mv in movements],
                }
    return best


def build_next_advice_prompt(
    workout: dict,
    plan_day: dict,
    recovery: dict,
    movement_names: list[str] | tuple[str, ...],
    *,
    feedback: list[str] | None = None,
    memory_section: str = "",
) -> list[dict]:
    """纯函数：组装下次训练建议 prompt（动作名表注入 system 约束模型）。

    V4-5 F3：feedback 非空时在计划日段之后、恢复指标段之前插入「用户反馈」段，
    并在 system 末追加附加要求；feedback 为空/None 时输出与原版逐字节一致。
    V5-2：memory_section 非空时追加到 user 段末尾；空/None 时输出与原版逐字节一致。
    """
    lines: list[str] = []
    lines.append(f"# 本次训练完成情况（{workout.get('date') or '未知日期'}）")
    if workout.get("title"):
        lines.append(f"标题：{workout['title']}")
    lines.append(
        f"时长：{_format_duration(workout.get('duration_s'))} | "
        f"热量：{workout.get('calories') or '-'} 千卡 | "
        f"平均心率：{workout.get('avg_hr') or '-'} bpm | "
        f"最大心率：{workout.get('max_hr') or '-'} bpm"
    )
    for mv in workout.get("movements") or []:
        sets = mv.get("sets") or []
        parts = []
        for s in sets:
            part = f"{s.get('weight')}{s.get('unit') or 'kg'}×{s.get('reps')}"
            if s.get("rpe") is not None:
                part += f"(RPE{s['rpe']})"
            if s.get("done") is False:
                part += "【未完成】"
            parts.append(part)
        lines.append(f"- {mv.get('name') or '未命名动作'}：" + "，".join(parts))

    lines.append("")
    lines.append(
        f"# 训记官方计划 · 下一次训练日（{plan_day.get('date')}，"
        f"计划：{plan_day.get('plan_name') or plan_day.get('plan_ref') or '未命名'}）"
    )
    for mv in plan_day.get("movements") or []:
        sets = mv.get("sets") or []
        if sets:
            parts = [f"{s.get('weight')}{s.get('unit') or 'kg'}×{s.get('reps')}" for s in sets]
            lines.append(f"- {mv.get('name') or '未命名动作'}：计划 {len(sets)} 组（" + "，".join(parts) + "）")
        else:
            lines.append(f"- {mv.get('name') or '未命名动作'}")

    # V4-5 F3：用户反馈段（来自本次训练后的追问对话，调用方已按"用户：/教练："格式化）
    if feedback:
        lines.append("")
        lines.append("# 用户反馈（来自本次训练后的讨论，请结合进建议）")
        for line in feedback:
            lines.append(f"- {line}")

    lines.append("")
    lines.append("# 近7天恢复指标")
    if recovery.get("days_count", 0) > 0:
        if recovery.get("avg_sleep_hours") is not None:
            lines.append(f"- 平均睡眠时长：{recovery['avg_sleep_hours']} 小时")
        if recovery.get("hrv_status"):
            lines.append(f"- HRV 状态：{recovery['hrv_status']}")
        if recovery.get("body_battery_high") is not None:
            lines.append(
                f"- 身体电量：高 {recovery.get('body_battery_high')} / 低 {recovery.get('body_battery_low')}"
            )
        if recovery.get("resting_hr") is not None:
            lines.append(f"- 平均静息心率：{recovery['resting_hr']} bpm")
        if recovery.get("stress_avg") is not None:
            lines.append(f"- 平均压力：{recovery['stress_avg']}")
    else:
        lines.append("- 近7天无恢复数据")

    # V5-2：长期记忆段追加到 user 末尾（空/None 时不改动，保持逐字节一致）
    if memory_section:
        lines.append("")
        lines.append(memory_section)

    system = (
        "你是一位资深力量训练教练。请对照训记官方计划的下一次训练日，结合本次训练完成情况"
        "与恢复指标，逐动作给出调整建议，粒度到「动作/重量/组数/次数」。\n"
        "输出要求：\n"
        "1. 先输出给人看的 Markdown 正文（计划对照与调整说明）；\n"
        "2. 再输出一个 ```json 围栏代码块，schema 为 next_advice_v1，结构：\n"
        '{"schema": "next_advice_v1", "next_plan_date": "YYYY-MM-DD", "suggestions": ['
        '{"movement": "标准动作中文名", "category": "auto_writable 或 manual", '
        '"original": {...}, "suggested": {...}, "reason": "理由"}]}\n'
        "3. category=auto_writable 仅用于对已发生训练的 RPE/难度等修正；"
        "category=manual 用于对计划本身的修改（需用户去训记 App 手动调整）；\n"
        "4. movement 只能使用下列训记标准动作中文名表中的名字，禁止自造动作名：\n"
        + "、".join(movement_names)
    )

    # V4-5 F3：注入用户反馈时附加约束（要求建议与反馈相符、不矛盾）
    if feedback:
        system += (
            "\n附加要求：用户反馈为训练者本人补充的第一手事实（如身体状态、临场情况），"
            "你的输出须与之相符，不得与之矛盾。"
        )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


def generate_next_advice(
    session: Session,
    workout_id: int,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
    feedback: list[str] | None = None,
    purpose: str | None = None,
) -> AIReport | None:
    """为单个 workout 生成下次训练建议并落库（type='next_advice'）。

    无计划缓存（找不到下一次训练日）时返回 None 且不调用模型；
    AI 输出未通过结构化校验（含非法动作名）时抛 NextAdviceParseError，不落库。
    feedback（V4-5 F3）：透传给 builder 用于在 user 段注入用户反馈。
    purpose（V4-5 fix1）：透传给 llm.chat 用于记账 llm_call 行；重生成场景
    传「next_advice_regen:w{id}」使 _check_regen_limit 能真实计数。
    """
    workout = session.get(Workout, workout_id)
    if workout is None or workout.deleted_at is not None:
        raise ValueError(f"workout {workout_id} 不存在")
    feedback = [*(feedback or []), *_training_feedback_lines(session, workout_id)] or None

    plan_day = query_next_plan_day(session, workout.date)
    if plan_day is None:
        return None

    movements = _parse_movements(workout)
    recovery = query_recovery_summary(session, workout.date)
    workout_dict = {
        "date": workout.date.isoformat(),
        "title": workout.title,
        "tags": workout.tags,
        "duration_s": workout.duration_s,
        "calories": workout.calories,
        "avg_hr": workout.avg_hr,
        "max_hr": workout.max_hr,
        "movements": movements,
    }
    # V5-2 / V5-3：注入长期记忆段（含 l3 前 12 周统计）
    from app.services.memory_distill import compose_memory_section_for
    from app.services.longterm_stats import query_longterm_stats
    try:
        l3 = query_longterm_stats(session, workout.date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("V5-3 longterm_stats 失败，l3=None：%s", exc)
        l3 = None
    memory_section = compose_memory_section_for(
        session, workout_dict, "next_advice", l3=l3,
    )
    messages = build_next_advice_prompt(
        workout_dict, plan_day, recovery, load_movement_names(),
        feedback=feedback, memory_section=memory_section,
    )

    if chat_fn is None:
        chat_fn = lambda msgs: llm.chat(  # noqa: E731
            msgs, session=session, purpose=purpose or "next_advice"
        )

    result = chat_fn(messages)
    content = result.get("content", "")
    # 先校验再落库：非法动作名/非法结构一律拒绝
    parse_next_advice(content)

    prompt_tokens = result.get("prompt_tokens") or 0
    completion_tokens = result.get("completion_tokens") or 0
    provider = _resolve_provider(session)
    model = result.get("model") or llm.get_selected_model(session, provider)
    cost = llm.compute_cost(
        provider, prompt_tokens, completion_tokens, model=model,
        cached_tokens=result.get("cached_tokens") or 0,
        cache_write_tokens=result.get("cache_write_tokens") or 0,
        cache_ttl=result.get("cache_ttl") or "5m",
    )

    plan_date = date.fromisoformat(plan_day["date"])
    report = AIReport(
        type="next_advice",
        workout_id=workout.id,
        period_start=workout.date,
        period_end=plan_date,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_estimate=round(cost, 6),
        content_md=content,
    )
    session.add(report)
    session.commit()
    return report


def _plan_cache_note(session: Session) -> str:
    """无下一次训练日时给出可读原因（供 run_daily_next_advices 摘要说明）。"""
    rows = session.query(XunjiPlan).all()
    if not rows:
        return "训记计划缓存为空，无法生成下次训练建议"
    statuses: set[str] = set()
    for row in rows:
        data = _parse_json(row.plan_json)
        if not isinstance(data, dict):
            continue
        # 兼容两种缓存结构：list 行顶层 status / get 行 plan.status
        status = data.get("status") or (data.get("plan") or {}).get("status")
        if status:
            statuses.add(str(status))
    if statuses and statuses <= {"ended"}:
        return "训记计划已全部结束（status=ended），无下一次训练日，跳过生成"
    return "计划缓存覆盖范围内无未来训练日，跳过生成"


def run_daily_next_advices(
    session: Session,
    day: date | str,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> dict:
    """为某日全部 workout 连锁生成下次训练建议（在单次点评之后触发）。

    幂等：同日同 workout 已存在 next_advice 则跳过。
    返回 summary：{"date", "generated", "skipped", "no_plan", "note", "reports"}。
    no_plan > 0 时 note 给出可读原因（如计划 status=ended 优雅跳过）。
    """
    day_date = date.fromisoformat(day) if isinstance(day, str) else day
    workouts = (
        session.query(Workout)
        .filter(Workout.date == day_date, Workout.deleted_at.is_(None))
        .order_by(Workout.id)
        .all()
    )

    reports: list[int] = []
    skipped = 0
    no_plan = 0
    for w in workouts:
        existing = session.scalars(
            select(AIReport).where(
                AIReport.workout_id == w.id,
                AIReport.type == "next_advice",
                AIReport.period_start == day_date,
            )
        ).first()
        if existing:
            skipped += 1
            continue
        report = generate_next_advice(session, w.id, chat_fn=chat_fn)
        if report is None:
            no_plan += 1
        else:
            reports.append(report.id)

    return {
        "date": day_date.isoformat(),
        "generated": len(reports),
        "skipped": skipped,
        "no_plan": no_plan,
        "note": _plan_cache_note(session) if no_plan else None,
        "reports": reports,
    }


# =====================================================================
# V2-8 计划级 AI 点评（type='plan_review'）
# =====================================================================

PLAN_REVIEW_SCHEMA = "plan_review_v1"
PLAN_REVIEW_FIELDS = ("weight", "reps", "sets", "add", "remove")


class PlanReviewParseError(ValueError):
    """计划点评的结构化 JSON 解析/校验失败。"""


def parse_plan_review(content_md: str) -> dict:
    """从 AI 输出中提取并校验 plan_review_v1 结构化 JSON 块。

    modifications 每条必须含：movement（标准动作名白名单内）/
    field（weight|reps|sets|add|remove）/ from / to / reason。
    任一校验失败抛 PlanReviewParseError。
    """
    if not content_md:
        raise PlanReviewParseError("内容为空，缺少 JSON 修改建议块")
    match = _ADVICE_BLOCK_RE.search(content_md)
    if match is None:
        raise PlanReviewParseError("缺少 ```json 修改建议块")
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise PlanReviewParseError(f"JSON 块解析失败: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != PLAN_REVIEW_SCHEMA:
        raise PlanReviewParseError(f"schema 必须为 {PLAN_REVIEW_SCHEMA}")
    if not isinstance(data.get("plan_date"), str) or not data["plan_date"].strip():
        raise PlanReviewParseError("缺少 plan_date")
    modifications = data.get("modifications")
    if not isinstance(modifications, list):
        raise PlanReviewParseError("modifications 必须为数组")

    valid_names = set(load_movement_names())
    for i, m in enumerate(modifications):
        if not isinstance(m, dict):
            raise PlanReviewParseError(f"第 {i + 1} 条修改建议不是对象")
        movement = m.get("movement")
        if not isinstance(movement, str) or movement.strip() not in valid_names:
            raise PlanReviewParseError(f"第 {i + 1} 条修改建议动作名非法: {movement!r}")
        if m.get("field") not in PLAN_REVIEW_FIELDS:
            raise PlanReviewParseError(
                f"第 {i + 1} 条修改建议 field 非法: {m.get('field')!r}"
            )
        for key in ("from", "to"):
            if key not in m:
                raise PlanReviewParseError(f"第 {i + 1} 条修改建议缺少 {key}")
        if not isinstance(m.get("reason"), str) or not m["reason"].strip():
            raise PlanReviewParseError(f"第 {i + 1} 条修改建议缺少 reason")
    return data


def query_last_similar_workout(
    session: Session,
    plan_day: dict,
    target_date: date,
) -> dict | None:
    """最近一次同类型 workout：标题与计划日标题一致优先，否则动作名重叠兜底。"""
    rows = (
        session.query(Workout)
        .filter(
            Workout.date < target_date,
            Workout.movements_json.isnot(None),
            Workout.deleted_at.is_(None),
        )
        .order_by(Workout.date.desc(), Workout.id.desc())
        .all()
    )
    title = (plan_day.get("title") or "").strip()
    plan_names = {
        (mv.get("name") or "").strip() for mv in plan_day.get("movements") or []
    } - {""}

    def to_dict(w: Workout, movements: list[dict]) -> dict:
        return {
            "date": w.date.isoformat(),
            "title": w.title,
            "tags": w.tags,
            "duration_s": w.duration_s,
            "calories": w.calories,
            "avg_hr": w.avg_hr,
            "max_hr": w.max_hr,
            "movements": movements,
        }

    fallback: dict | None = None
    for w in rows:
        movements = _parse_movements(w)
        if title and (w.title or "").strip() == title:
            return to_dict(w, movements)
        if fallback is None:
            w_names = {(m.get("name") or "").strip() for m in movements}
            if plan_names & w_names:
                fallback = to_dict(w, movements)
    return fallback


def query_part_volume_trend(
    session: Session,
    plan_day: dict,
    target_date: date,
    *,
    weeks: int = 4,
) -> list[dict]:
    """近 N 周计划涉及部位的容量趋势（复用周期汇总 + 部位归类）。"""
    from app.services import stats as stats_service

    parts = {
        stats_service.classify_part(mv.get("name"))
        for mv in plan_day.get("movements") or []
    }
    summary = query_period_training_summary(
        session,
        target_date - timedelta(weeks=weeks),
        target_date - timedelta(days=1),
    )
    return [p for p in summary["part_distribution"] if p["part"] in parts]


def build_plan_review_prompt(
    plan_day: dict,
    last_workout: dict | None,
    part_trend: list[dict],
    recovery: dict,
    movement_names: list[str] | tuple[str, ...],
) -> list[dict]:
    """纯函数：组装计划级点评 prompt（动作名表注入 system 约束模型）。"""
    lines: list[str] = []
    lines.append(
        f"# 训记官方计划 · {plan_day.get('date')}（计划："
        f"{plan_day.get('plan_name') or plan_day.get('plan_ref') or '未命名'}"
        f"{(' · ' + plan_day['title']) if plan_day.get('title') else ''}）"
    )
    for mv in plan_day.get("movements") or []:
        sets = mv.get("sets") or []
        if sets:
            parts = [f"{s.get('weight')}{s.get('unit') or 'kg'}×{s.get('reps')}" for s in sets]
            lines.append(f"- {mv.get('name') or '未命名动作'}：计划 {len(sets)} 组（" + "，".join(parts) + "）")
        else:
            lines.append(f"- {mv.get('name') or '未命名动作'}")

    lines.append("")
    lines.append("# 最近一次同类型训练完成情况")
    if last_workout:
        lines.append(
            f"日期：{last_workout.get('date')} | 标题：{last_workout.get('title') or '-'} | "
            f"时长：{_format_duration(last_workout.get('duration_s'))} | "
            f"热量：{last_workout.get('calories') or '-'} 千卡 | "
            f"平均心率：{last_workout.get('avg_hr') or '-'} bpm"
        )
        for mv in last_workout.get("movements") or []:
            sets = mv.get("sets") or []
            parts = []
            for s in sets:
                part = f"{s.get('weight')}{s.get('unit') or 'kg'}×{s.get('reps')}"
                if s.get("rpe") is not None:
                    part += f"(RPE{s['rpe']})"
                if s.get("done") is False:
                    part += "【未完成】"
                parts.append(part)
            lines.append(f"- {mv.get('name') or '未命名动作'}：" + "，".join(parts))
    else:
        lines.append("- 无同类型训练历史")

    lines.append("")
    lines.append("# 近4周同部位容量趋势")
    if part_trend:
        for p in part_trend:
            lines.append(f"- {p['part']}：{p['sets']} 组 / {p['volume_kg']} kg")
    else:
        lines.append("- 近4周无同部位训练记录")

    lines.append("")
    lines.append("# 近7天恢复指标")
    if recovery.get("days_count", 0) > 0:
        if recovery.get("avg_sleep_hours") is not None:
            lines.append(f"- 平均睡眠时长：{recovery['avg_sleep_hours']} 小时")
        if recovery.get("hrv_status"):
            lines.append(f"- HRV 状态：{recovery['hrv_status']}")
        if recovery.get("body_battery_high") is not None:
            lines.append(
                f"- 身体电量：高 {recovery.get('body_battery_high')} / 低 {recovery.get('body_battery_low')}"
            )
        if recovery.get("resting_hr") is not None:
            lines.append(f"- 平均静息心率：{recovery['resting_hr']} bpm")
        if recovery.get("stress_avg") is not None:
            lines.append(f"- 平均压力：{recovery['stress_avg']}")
    else:
        lines.append("- 近7天无恢复数据")

    if recovery.get("weight_trend"):
        lines.append("- 近4周体重趋势（kg）：")
        for item in recovery["weight_trend"]:
            lines.append(f"  - {item['date']}：{item['value']} kg")
    else:
        lines.append("- 近4周无体重记录")

    system = (
        "你是一位资深力量训练教练。请针对训记官方计划的指定训练日，结合最近一次同类型"
        "训练完成情况、近4周同部位容量趋势、恢复指标与体重趋势，点评该计划日安排是否合理，"
        "并给出逐动作的调整建议（重量/次数/组数/增删动作）。\n"
        "输出要求：\n"
        "1. 先输出给人看的 Markdown 正文（计划合理性点评与调整说明）；\n"
        "2. 再输出一个 ```json 围栏代码块，schema 为 plan_review_v1，结构：\n"
        '{"schema": "plan_review_v1", "plan_date": "YYYY-MM-DD", "modifications": ['
        '{"movement": "标准动作中文名", "field": "weight|reps|sets|add|remove", '
        '"from": "原计划", "to": "建议改为", "reason": "理由"}]}\n'
        "3. 训记计划接口只读，所有修改建议仅供用户去训记 App 手动调整，"
        "严禁暗示可以自动写回计划；\n"
        "4. movement 只能使用下列训记标准动作中文名表中的名字，禁止自造动作名：\n"
        + "、".join(movement_names)
    )

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


def generate_plan_review(
    session: Session,
    target_date: date | str,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> AIReport | None:
    """为某日计划训练日生成计划级点评并落库（type='plan_review'）。

    - 无计划日（休息日/缓存缺失/计划已结束）返回 None，不调用模型，
      可读原因见 plans.plan_day_skip_reason；
    - AI 输出未通过结构化校验（含非法动作名）时重试 1 次，仍失败抛
      PlanReviewParseError，不落库；
    - 幂等覆盖：同日已有 plan_review 先删旧再生成（用户会反复调整计划，
      与 next_advice 的跳过策略不同）。
    """
    target = date.fromisoformat(target_date) if isinstance(target_date, str) else target_date

    plan_day = plan_service.query_plan_day(session, target)
    if plan_day is None:
        return None

    last_workout = query_last_similar_workout(session, plan_day, target)
    part_trend = query_part_volume_trend(session, plan_day, target)
    recovery = query_recovery_summary(session, target)  # 含近4周体重趋势
    messages = build_plan_review_prompt(
        plan_day, last_workout, part_trend, recovery, load_movement_names()
    )

    if chat_fn is None:
        chat_fn = lambda msgs: llm.chat(  # noqa: E731
            msgs, session=session, purpose="plan_review"
        )

    result = chat_fn(messages)
    content = result.get("content", "")
    try:
        parse_plan_review(content)
    except PlanReviewParseError:
        # 校验失败重试 1 次；仍失败向外抛，不落库
        result = chat_fn(messages)
        content = result.get("content", "")
        parse_plan_review(content)

    prompt_tokens = result.get("prompt_tokens") or 0
    completion_tokens = result.get("completion_tokens") or 0
    provider = _resolve_provider(session)
    model = result.get("model") or llm.get_selected_model(session, provider)
    cost = llm.compute_cost(
        provider, prompt_tokens, completion_tokens, model=model,
        cached_tokens=result.get("cached_tokens") or 0,
        cache_write_tokens=result.get("cache_write_tokens") or 0,
        cache_ttl=result.get("cache_ttl") or "5m",
    )

    # 幂等覆盖：先删旧再生成
    session.query(AIReport).filter(
        AIReport.type == "plan_review",
        AIReport.period_start == target,
    ).delete()
    report = AIReport(
        type="plan_review",
        workout_id=None,
        period_start=target,
        period_end=target,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cost_estimate=round(cost, 6),
        content_md=content,
    )
    session.add(report)
    session.commit()
    return report


# =====================================================================
# V2-2 周期复盘（type='weekly' / 'monthly'）
# =====================================================================

WEEKLY_SECTIONS = (
    "本周概览", "部位分布与容量", "PR 事件",
    "睡眠与恢复关联", "上周建议执行情况", "下周建议",
)
MONTHLY_SECTIONS = (
    "月度概览", "计划完成率", "训练趋势", "体成分变化", "下月建议",
)

# 上周复盘回读注入 prompt 的最大字符数（AI 分析只发最小必要数据子集）
_PREV_REVIEW_MAX_CHARS = 3000


def week_range(day: date) -> tuple[date, date]:
    """ISO 周区间（周一至周日）。"""
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def month_range(day: date) -> tuple[date, date]:
    """自然月区间。"""
    start = day.replace(day=1)
    if start.month == 12:
        next_month = start.replace(year=start.year + 1, month=1)
    else:
        next_month = start.replace(month=start.month + 1)
    return start, next_month - timedelta(days=1)


def query_period_training_summary(
    session: Session, start: date, end: date
) -> dict:
    """周期内全部融合训练汇总：频率 / 部位分布 / 总容量 / 时长 / 热量。"""
    from app.services import stats as stats_service

    rows = (
        session.query(Workout)
        .filter(
            Workout.date >= start,
            Workout.date <= end,
            Workout.deleted_at.is_(None),
        )
        .order_by(Workout.date, Workout.id)
        .all()
    )

    total_volume = 0.0
    total_duration = 0
    total_calories = 0
    part_stats: dict[str, dict] = {}
    workouts: list[dict] = []
    for w in rows:
        movements = _parse_movements(w)
        volume = 0.0
        for mv in movements:
            part = stats_service.classify_part(mv.get("name"))
            entry = part_stats.setdefault(part, {"part": part, "sets": 0, "volume_kg": 0.0})
            for s in mv.get("sets") or []:
                v = stats_service.set_volume_kg(s)
                if v > 0:
                    entry["sets"] += 1
                    entry["volume_kg"] += v
                    volume += v
        total_volume += volume
        total_duration += w.duration_s or 0
        total_calories += w.calories or 0
        workouts.append({
            "date": w.date.isoformat(),
            "title": w.title,
            "volume_kg": round(volume, 2),
            "duration_s": w.duration_s,
            "calories": w.calories,
        })

    part_distribution = sorted(
        (
            {**p, "volume_kg": round(p["volume_kg"], 2)}
            for p in part_stats.values()
        ),
        key=lambda p: p["volume_kg"],
        reverse=True,
    )
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "workout_count": len(rows),
        "training_days": len({w.date for w in rows}),
        "total_volume_kg": round(total_volume, 2),
        "total_duration_s": total_duration,
        "total_calories": total_calories,
        "part_distribution": part_distribution,
        "workouts": workouts,
    }


def query_pr_events(session: Session, start: date, end: date) -> list[dict]:
    """PR 事件：周期内某动作最佳重量超过该动作周期前的历史最大重量。"""
    def best_weights(s: date, e: date) -> dict[str, tuple[float, str | None]]:
        rows = (
            session.query(Workout)
            .filter(Workout.date >= s, Workout.date <= e,
                    Workout.movements_json.isnot(None),
                    Workout.deleted_at.is_(None))
            .order_by(Workout.date)
            .all()
        )
        best: dict[str, tuple[float, str | None]] = {}
        for w in rows:
            for mv in _parse_movements(w):
                name = (mv.get("name") or "").strip()
                if not name:
                    continue
                for st in mv.get("sets") or []:
                    if st.get("done", True) is False:
                        continue
                    weight = _float_or_none(st.get("weight")) or 0.0
                    reps = _int_or_none(st.get("reps")) or 0
                    if weight <= 0 or reps <= 0:
                        continue
                    if name not in best or weight > best[name][0]:
                        best[name] = (weight, w.date.isoformat())
        return best

    # 周期前历史最佳（有记录起点较早，全量扫描即可，单用户数据量可控）
    history = best_weights(date(1970, 1, 1), start - timedelta(days=1))
    current = best_weights(start, end)

    events: list[dict] = []
    for name, (weight, day) in current.items():
        prev = history.get(name)
        if prev is not None and weight > prev[0]:
            events.append({
                "movement": name,
                "date": day,
                "weight": round(weight, 2),
                "prev_best": round(prev[0], 2),
            })
    return sorted(events, key=lambda e: (e["date"], e["movement"]))


def query_plan_completion(session: Session, start: date, end: date) -> dict:
    """训记官方计划完成率：周期内计划训练日 vs workout 表实际训练日。"""
    rows = (
        session.query(XunjiPlan)
        .filter(
            XunjiPlan.plan_json.isnot(None),
            XunjiPlan.date_from.isnot(None),
            XunjiPlan.date_to.isnot(None),
            XunjiPlan.date_from <= end,
            XunjiPlan.date_to >= start,
        )
        .all()
    )
    planned_dates: set[str] = set()
    plan_name: str | None = None
    for row in rows:
        data = _parse_json(row.plan_json)
        if not isinstance(data, dict):
            continue
        plan_name = plan_name or (data.get("plan") or {}).get("name")
        for day in data.get("days") or []:
            day_str = day.get("date") or day.get("datestr")
            movements = day.get("movements") or (day.get("workout") or {}).get("movements") or []
            if not day_str or not movements:
                continue
            try:
                day_date = date.fromisoformat(day_str)
            except (ValueError, TypeError):
                continue
            if start <= day_date <= end:
                planned_dates.add(day_str)

    actual_dates = {
        w.date.isoformat()
        for w in session.query(Workout)
        .filter(
            Workout.date >= start,
            Workout.date <= end,
            Workout.deleted_at.is_(None),
        )
        .all()
    }
    completed = planned_dates & actual_dates
    return {
        "plan_name": plan_name,
        "planned_days": len(planned_dates),
        "completed_days": len(completed),
        "rate": round(len(completed) / len(planned_dates), 3) if planned_dates else None,
        "missed_dates": sorted(planned_dates - actual_dates),
    }


def query_body_composition(session: Session, start: date, end: date) -> dict:
    """体成分变化：体重 / 体脂率的首末值与差值。"""
    result: dict[str, dict | None] = {}
    for metric_type in ("weight", "bodyfat"):
        rows = (
            session.query(BodyMetric)
            .filter(
                BodyMetric.type == metric_type,
                BodyMetric.date >= start,
                BodyMetric.date <= end,
            )
            .order_by(BodyMetric.date)
            .all()
        )
        if not rows:
            result[metric_type] = None
            continue
        first, last = rows[0], rows[-1]
        result[metric_type] = {
            "first": round(first.value, 2),
            "last": round(last.value, 2),
            "delta": round(last.value - first.value, 2),
            "count": len(rows),
            "unit": first.unit,
        }
    return result


def query_previous_review(
    session: Session, report_type: str, period_start: date
) -> dict | None:
    """上一期同类型复盘报告（供模型自评上期建议执行情况）。"""
    row = (
        session.query(AIReport)
        .filter(AIReport.type == report_type, AIReport.period_start < period_start)
        .order_by(AIReport.period_start.desc(), AIReport.id.desc())
        .first()
    )
    if row is None:
        return None
    return {
        "period_start": row.period_start.isoformat() if row.period_start else None,
        "period_end": row.period_end.isoformat() if row.period_end else None,
        "content_md": row.content_md or "",
    }


def _append_summary_lines(lines: list[str], summary: dict) -> None:
    lines.append(
        f"- 训练次数：{summary['workout_count']} 次 / {summary['training_days']} 天"
    )
    lines.append(
        f"- 总容量：{summary['total_volume_kg']} kg | "
        f"总时长：{_format_duration(summary['total_duration_s'])} | "
        f"总热量：{summary['total_calories']} 千卡"
    )
    if summary["part_distribution"]:
        lines.append("- 部位分布：")
        for p in summary["part_distribution"]:
            lines.append(
                f"  - {p['part']}：{p['sets']} 组，容量 {p['volume_kg']} kg"
            )
    else:
        lines.append("- 本周期无训练记录")
    if summary["workouts"]:
        lines.append("- 每次训练：")
        for w in summary["workouts"]:
            lines.append(
                f"  - {w['date']} {w['title'] or '未命名'}：容量 {w['volume_kg']} kg，"
                f"时长 {_format_duration(w['duration_s'])}，{w['calories'] or '-'} 千卡"
            )


def _append_recovery_lines(lines: list[str], recovery: dict, label: str) -> None:
    lines.append(f"# {label}")
    if recovery.get("days_count", 0) > 0:
        if recovery.get("avg_sleep_hours") is not None:
            lines.append(f"- 平均睡眠时长：{recovery['avg_sleep_hours']} 小时")
        if recovery.get("avg_deep_ratio") is not None:
            lines.append(f"- 平均深睡比例：{round(recovery['avg_deep_ratio'] * 100, 1)}%")
        if recovery.get("hrv_status_list"):
            lines.append(f"- HRV 状态序列：{'、'.join(recovery['hrv_status_list'])}")
        if recovery.get("resting_hr") is not None:
            lines.append(f"- 平均静息心率：{recovery['resting_hr']} bpm")
        if recovery.get("stress_avg") is not None:
            lines.append(f"- 平均压力：{recovery['stress_avg']}")
    else:
        lines.append("- 本周期无恢复数据")


_ECHARTS_REQUIREMENT = (
    "除上述章节外，文末必须附加一个 ```echarts 围栏代码块，内容为合法的 ECharts "
    "option JSON（前端直接渲染），用于可视化本周期关键数据（如部位分布饼图或容量柱状图）。"
)


def build_weekly_prompt(
    summary: dict,
    recovery: dict,
    pr_events: list[dict],
    prev_review: dict | None,
    *,
    memory_section: str = "",
) -> list[dict]:
    """纯函数：组装周复盘 prompt（含上周建议回读，供模型自评执行情况）。

    V5-2：memory_section 非空时追加到 user 段末尾；空/None 时输出与原版逐字节一致。
    """
    lines: list[str] = []
    lines.append(f"# 本周训练汇总（{summary['start']} ~ {summary['end']}）")
    _append_summary_lines(lines, summary)

    lines.append("")
    lines.append("# 本周 PR 事件（突破历史最大重量）")
    if pr_events:
        for e in pr_events:
            lines.append(
                f"- {e['date']} {e['movement']}：{e['weight']} kg（原纪录 {e['prev_best']} kg）"
            )
    else:
        lines.append("- 本周无 PR 事件")

    lines.append("")
    _append_recovery_lines(lines, recovery, "本周睡眠与 HRV 趋势")

    lines.append("")
    lines.append("# 上周复盘报告（请自评其中建议的执行情况）")
    if prev_review:
        lines.append(
            f"上周区间：{prev_review['period_start']} ~ {prev_review['period_end']}"
        )
        lines.append(prev_review["content_md"][:_PREV_REVIEW_MAX_CHARS])
    else:
        lines.append("上周无复盘报告（本周为首次复盘）。")

    # V5-2：长期记忆段追加到 user 末尾
    if memory_section:
        lines.append("")
        lines.append(memory_section)

    system = (
        "你是一位资深力量训练教练。请根据本周训练汇总、PR 事件、睡眠与 HRV 趋势，"
        "以及上周复盘中的建议，撰写周复盘报告。输出为 Markdown，必须且只能包含以下章节"
        "（按顺序），另加文末的 echarts 数据块：\n"
        + "\n".join(f"## {s}" for s in WEEKLY_SECTIONS)
        + "\n「上周建议执行情况」一节须逐条对照上周建议评价完成度；若上周无复盘报告，"
        "该节说明即可。\n" + _ECHARTS_REQUIREMENT
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


def build_monthly_prompt(
    summary: dict,
    plan_completion: dict,
    body_composition: dict,
    recovery: dict,
    *,
    memory_section: str = "",
) -> list[dict]:
    """纯函数：组装月复盘 prompt（含计划完成率与体成分变化）。

    V5-2：memory_section 非空时追加到 user 段末尾；空/None 时输出与原版逐字节一致。
    """
    lines: list[str] = []
    lines.append(f"# 本月训练汇总（{summary['start']} ~ {summary['end']}）")
    _append_summary_lines(lines, summary)

    lines.append("")
    lines.append("# 训记官方计划完成率")
    if plan_completion["planned_days"] > 0:
        lines.append(f"- 计划：{plan_completion['plan_name'] or '未命名计划'}")
        lines.append(
            f"- 计划训练日：{plan_completion['planned_days']} 天，"
            f"实际完成：{plan_completion['completed_days']} 天，"
            f"完成率：{round(plan_completion['rate'] * 100, 1)}%"
        )
        if plan_completion["missed_dates"]:
            lines.append(f"- 错过日期：{'、'.join(plan_completion['missed_dates'])}")
    else:
        lines.append("- 本周期无训记计划缓存，无法计算完成率")

    lines.append("")
    lines.append("# 体成分变化")
    label = {"weight": "体重", "bodyfat": "体脂率"}
    for key in ("weight", "bodyfat"):
        item = body_composition.get(key)
        if item:
            sign = "+" if item["delta"] > 0 else ""
            lines.append(
                f"- {label[key]}：{item['first']} → {item['last']} {item['unit']}"
                f"（{sign}{item['delta']}，{item['count']} 条记录）"
            )
        else:
            lines.append(f"- {label[key]}：本周期无体重记录" if key == "weight"
                         else f"- {label[key]}：本周期无记录")

    lines.append("")
    _append_recovery_lines(lines, recovery, "本月睡眠与恢复概况")

    # V5-2：长期记忆段追加到 user 末尾
    if memory_section:
        lines.append("")
        lines.append(memory_section)

    system = (
        "你是一位资深力量训练教练。请根据本月训练汇总、训记计划完成率、体成分变化"
        "与睡眠恢复概况，撰写月复盘报告。输出为 Markdown，必须且只能包含以下章节"
        "（按顺序），另加文末的 echarts 数据块：\n"
        + "\n".join(f"## {s}" for s in MONTHLY_SECTIONS)
        + "\n" + _ECHARTS_REQUIREMENT
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _generate_period_review(
    session: Session,
    report_type: str,
    period_start: date,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
    replace_report: AIReport | None = None,
) -> AIReport:
    """周/月复盘共用生成流程；replace_report 仅在生成成功后原位更新。"""
    # V5-2 / V5-3：周/月无具体 workout；l3 锚点 = start，查前 12 周不含本期
    from app.services.memory_distill import compose_memory_section_for
    from app.services.longterm_stats import filter_period_l3, query_longterm_stats

    if report_type == "weekly":
        start, end = week_range(period_start)
        summary = query_period_training_summary(session, start, end)
        recovery = query_recovery_summary(session, end, days=7)
        pr_events = query_pr_events(session, start, end)
        prev = query_previous_review(session, "weekly", start)
        try:
            l3 = filter_period_l3(query_longterm_stats(session, start))
        except Exception as exc:  # noqa: BLE001
            logger.warning("V5-3 longterm_stats 失败，l3=None：%s", exc)
            l3 = None
        memory_section = compose_memory_section_for(
            session, {}, report_type, l3=l3,
        )
        messages = build_weekly_prompt(
            summary, recovery, pr_events, prev, memory_section=memory_section,
        )
    else:
        start, end = month_range(period_start)
        summary = query_period_training_summary(session, start, end)
        recovery = query_recovery_summary(session, end, days=30)
        plan_completion = query_plan_completion(session, start, end)
        body_composition = query_body_composition(session, start, end)
        try:
            l3 = filter_period_l3(query_longterm_stats(session, start))
        except Exception as exc:  # noqa: BLE001
            logger.warning("V5-3 longterm_stats 失败，l3=None：%s", exc)
            l3 = None
        memory_section = compose_memory_section_for(
            session, {}, report_type, l3=l3,
        )
        messages = build_monthly_prompt(
            summary, plan_completion, body_composition, recovery,
            memory_section=memory_section,
        )

    if chat_fn is None:
        chat_fn = lambda msgs: llm.chat(  # noqa: E731
            msgs, session=session, purpose=report_type
        )

    result = chat_fn(messages)
    content = result.get("content", "")
    prompt_tokens = result.get("prompt_tokens") or 0
    completion_tokens = result.get("completion_tokens") or 0

    provider = _resolve_provider(session)
    model = result.get("model") or llm.get_selected_model(session, provider)
    cost = llm.compute_cost(
        provider, prompt_tokens, completion_tokens, model=model,
        cached_tokens=result.get("cached_tokens") or 0,
        cache_write_tokens=result.get("cache_write_tokens") or 0,
        cache_ttl=result.get("cache_ttl") or "5m",
    )

    report = replace_report or AIReport(type=report_type, workout_id=None)
    report.period_start = start
    report.period_end = end
    report.model = model
    report.prompt_tokens = prompt_tokens
    report.completion_tokens = completion_tokens
    report.cost_estimate = round(cost, 6)
    report.content_md = content
    report.created_at = datetime.now()
    if replace_report is None:
        session.add(report)
    session.commit()
    return report


def regenerate_period_review(
    session: Session,
    report_id: int,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> AIReport:
    """按报告原周期读取最新真实数据，成功后原位替换；失败时旧报告保持不变。"""
    report = session.get(AIReport, report_id)
    if report is None:
        raise ValueError("报告不存在")
    if report.type not in ("weekly", "monthly") or report.period_start is None:
        raise ValueError("仅周复盘和月复盘支持重新生成")
    return _generate_period_review(
        session,
        report.type,
        report.period_start,
        chat_fn=chat_fn,
        replace_report=report,
    )


def generate_weekly_review(
    session: Session,
    week_day: date,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> AIReport:
    """生成 week_day 所在 ISO 周（周一至周日）的周复盘。"""
    return _generate_period_review(session, "weekly", week_day, chat_fn=chat_fn)


def generate_monthly_review(
    session: Session,
    month_day: date,
    *,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> AIReport:
    """生成 month_day 所在自然月的月复盘。"""
    return _generate_period_review(session, "monthly", month_day, chat_fn=chat_fn)


def _write_review_job_run(session: Session, job_name: str, started_at: datetime,
                          result: dict) -> None:
    import json as _json

    session.add(JobRun(
        job_name=job_name,
        started_at=started_at,
        finished_at=datetime.now(),
        status=result["status"],
        error=result["error"],
        detail_json=_json.dumps(result["detail"], ensure_ascii=False, default=str),
    ))
    session.commit()


def _run_period_review(
    report_type: str,
    day: date | str | None,
    *,
    session: Session | None = None,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> dict:
    """周/月复盘编排：幂等（同周期已存在则跳过），每次运行写 JobRun，失败不外抛。"""
    from app.db import SessionLocal

    job_name = f"{report_type}_review"
    if day is None:
        day_date = date.today()
    elif isinstance(day, str):
        day_date = date.fromisoformat(day)
    else:
        day_date = day
    range_fn = week_range if report_type == "weekly" else month_range
    start, end = range_fn(day_date)

    own_session = session is None
    session = session or SessionLocal()
    started_at = datetime.now()
    try:
        detail: dict[str, Any] = {
            "period_start": start.isoformat(), "period_end": end.isoformat(),
        }
        existing = session.scalars(
            select(AIReport).where(
                AIReport.type == report_type,
                AIReport.period_start == start,
            )
        ).first()
        if existing is not None:
            detail["report_id"] = existing.id
            result = {"status": "success", "error": None, "detail": detail,
                      "generated": False, "skipped": True,
                      "report_id": existing.id,
                      "period_start": start.isoformat(), "period_end": end.isoformat()}
            _write_review_job_run(session, job_name, started_at, result)
            return result

        try:
            report = _generate_period_review(
                session, report_type, start, chat_fn=chat_fn
            )
        except Exception as exc:
            detail["reason"] = "generate_failed"
            result = {"status": "failed", "error": str(exc), "detail": detail,
                      "generated": False, "skipped": False, "report_id": None,
                      "period_start": start.isoformat(), "period_end": end.isoformat()}
            _write_review_job_run(session, job_name, started_at, result)
            return result

        detail["report_id"] = report.id
        result = {"status": "success", "error": None, "detail": detail,
                  "generated": True, "skipped": False, "report_id": report.id,
                  "period_start": start.isoformat(), "period_end": end.isoformat()}
        _write_review_job_run(session, job_name, started_at, result)
        return result
    finally:
        if own_session:
            session.close()


def run_weekly_review(
    day: date | str | None = None,
    *,
    session: Session | None = None,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> dict:
    """每周日 21:13 调度：生成 day（默认今天）所在周的周复盘。"""
    return _run_period_review("weekly", day, session=session, chat_fn=chat_fn)


def run_monthly_review(
    day: date | str | None = None,
    *,
    session: Session | None = None,
    chat_fn: Callable[[list[dict]], dict] | None = None,
) -> dict:
    """每月 1 日 09:23 调度：生成 day 所在月的月复盘（调度器传入前一天，即复盘上月）。"""
    return _run_period_review("monthly", day, session=session, chat_fn=chat_fn)
