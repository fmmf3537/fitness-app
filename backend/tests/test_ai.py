"""V1-3 AI 单次训练点评服务测试。"""
import json
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
from tests.conftest import make_garmin_activity, make_xunji_train

from app.adapters.llm import LLMError
from app.models import AIReport, BodyMetric, GarminDaily, JobRun, Workout
from app.services import ai as ai_mod
from app.services.ai import (
    PROMPT_SECTIONS,
    build_session_review_prompt,
    generate_session_review,
    query_activity_history,
    query_cardio_metrics,
    query_movement_history,
    query_recovery_summary,
    run_daily_reviews,
)
from app.services.fuse import fuse_workout
from app.services.sync import daily_sync

DAY = date(2026, 8, 3)


def _workout_dict(**overrides):
    base = {
        "date": "2026-08-03",
        "title": "背部训练",
        "tags": "strength_training",
        "duration_s": 3600,
        "calories": 456,
        "avg_hr": 118,
        "max_hr": 152,
        "movements": [
            {
                "name": "引体向上",
                "sets": [
                    {"weight": "0", "unit": "kg", "reps": "8", "done": True},
                    {"weight": "0", "unit": "kg", "reps": "7", "done": True},
                ],
            },
            {
                "name": "杠铃划船",
                "sets": [{"weight": 60, "unit": "kg", "reps": 10, "done": True, "rpe": 8}],
            },
        ],
    }
    base.update(overrides)
    return base


def _history_dict():
    return {
        "引体向上": {
            "count": 3,
            "pr_weight": 5.0,
            "recent": [
                {"date": "2026-07-28", "best_weight": 0.0, "best_reps": 10,
                 "total_volume": 0.0, "sets_count": 3},
                {"date": "2026-07-21", "best_weight": 0.0, "best_reps": 9,
                 "total_volume": 0.0, "sets_count": 3},
            ],
        }
    }


def _recovery_dict():
    return {
        "days_count": 7,
        "avg_sleep_hours": 7.2,
        "avg_deep_ratio": 0.18,
        "hrv_status": "balanced",
        "body_battery_high": 95,
        "body_battery_low": 15,
        "resting_hr": 58,
        "stress_avg": 35,
        "weight_trend": [{"date": "2026-08-02", "value": 72.4}],
        "training_readiness": None,
    }


class TestBuildPrompt:
    def test_returns_system_and_user_messages(self):
        messages = build_session_review_prompt(_workout_dict(), _history_dict(), _recovery_dict())
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"

    def test_prompt_contains_required_sections(self):
        messages = build_session_review_prompt(_workout_dict(), _history_dict(), _recovery_dict())
        user = messages[1]["content"]
        assert "本次训练（2026-08-03）" in user
        assert "背部训练" in user
        assert "引体向上" in user
        assert "杠铃划船" in user
        assert "近4周同动作历史" in user
        assert "个人纪录（PR）重量：5.0 kg" in user
        assert "近7天恢复数据" in user
        assert "平均睡眠时长：7.2 小时" in user
        assert "HRV 状态：balanced" in user
        assert "训练准备度：当前未接入" in user
        for section in PROMPT_SECTIONS:
            assert section in messages[0]["content"]

    def test_prompt_handles_no_movements(self):
        messages = build_session_review_prompt(_workout_dict(movements=[]), {}, _recovery_dict())
        assert "无动作数据" in messages[1]["content"]


class TestCardioPrompt:
    """V4-11：有氧活动把距离/配速/心率区间注入点评 prompt。"""

    @staticmethod
    def _cardio_workout(**overrides):
        base = _workout_dict(
            title="晨跑",
            tags="running",
            duration_s=2220,
            calories=417,
            avg_hr=139,
            max_hr=156,
            movements=[],
            cardio={
                "distance_m": 5020.0,
                "avg_pace_s_per_km": 442.2,
                "avg_speed_kmh": 8.1,
                "hr_zone_s": [180, 640, 980, 420, 0],
            },
        )
        base.update(overrides)
        return base

    def test_renders_distance_pace_and_zones(self):
        user = build_session_review_prompt(
            self._cardio_workout(), {}, _recovery_dict()
        )[1]["content"]
        assert "距离：5.02 公里" in user
        assert "平均配速：7'22\"/km" in user
        assert "心率区间（佳明实测）：Z1 3:00 | Z2 10:40 | Z3 16:20 | Z4 7:00" in user

    def test_cardio_does_not_claim_no_data(self):
        user = build_session_review_prompt(
            self._cardio_workout(), {}, _recovery_dict()
        )[1]["content"]
        assert "- 无动作数据" not in user
        assert "本次为有氧活动，无组次数据" in user

    def test_cycling_uses_speed_instead_of_pace(self):
        user = build_session_review_prompt(
            self._cardio_workout(
                tags="cycling",
                cardio={
                    "distance_m": 20400.0,
                    "avg_pace_s_per_km": 176.5,
                    "avg_speed_kmh": 20.4,
                    "hr_zone_s": None,
                },
            ),
            {},
            _recovery_dict(),
        )[1]["content"]
        assert "距离：20.40 公里" in user
        assert "平均速度：20.4 km/h" in user
        assert "平均配速" not in user
        assert "心率区间（佳明实测）" not in user

    def test_history_carries_distance_and_pace(self):
        task = self._cardio_workout()
        history = {
            "count": 2,
            "avg_duration_s": 2400,
            "avg_hr": 141,
            "avg_distance_m": 4800.0,
            "avg_pace_s_per_km": 500.0,
            "recent": [
                {
                    "date": "2026-07-30",
                    "duration_s": 2400,
                    "avg_hr": 140,
                    "max_hr": 158,
                    "calories": 430,
                    "distance_m": 4800.0,
                    "avg_pace_s_per_km": 500.0,
                }
            ],
        }
        user = build_session_review_prompt(
            task, {}, _recovery_dict(), activity_history=history
        )[1]["content"]
        assert "近4周同类活动（跑步）历史" in user
        assert "平均距离：4.80 公里 | 平均配速：8'20\"/km" in user
        assert "距离 4.80 公里" in user

    def test_without_cardio_keeps_legacy_prompt(self):
        user = build_session_review_prompt(
            _workout_dict(movements=[]), {}, _recovery_dict()
        )[1]["content"]
        assert "- 无动作数据" in user
        assert "平均配速" not in user
        assert "心率区间" not in user

    def test_renders_cadence_and_half_split(self):
        """V4-12：步频与前后半程配速/心率进入 prompt。"""
        cardio = {
            "distance_m": 4950.0,
            "avg_pace_s_per_km": 363.6,
            "avg_speed_kmh": 9.9,
            "hr_zone_s": None,
            "avg_cadence_spm": 170.0,
            "max_cadence_spm": 182.0,
            "first_half_pace_s_per_km": 333.3,
            "second_half_pace_s_per_km": 400.0,
            "first_half_hr": 140.0,
            "second_half_hr": 150.0,
            "has_details": True,
        }
        user = build_session_review_prompt(
            self._cardio_workout(cardio=cardio), {}, _recovery_dict()
        )[1]["content"]
        assert "步频：170 spm（最高 182）" in user
        assert (
            "分段配速：前半程 5'33\"/km（心率 140） → "
            "后半程 6'40\"/km（心率 150），后半程慢 20.0%"
        ) in user
        assert "起步过快" in user

    def test_cycling_split_uses_speed(self):
        cardio = {
            "distance_m": 20400.0,
            "avg_pace_s_per_km": 176.5,
            "avg_speed_kmh": 20.4,
            "hr_zone_s": None,
            "avg_cadence_spm": None,
            "max_cadence_spm": None,
            "first_half_pace_s_per_km": 170.0,
            "second_half_pace_s_per_km": 185.0,
            "first_half_hr": None,
            "second_half_hr": None,
            "has_details": True,
        }
        user = build_session_review_prompt(
            self._cardio_workout(tags="cycling", cardio=cardio), {}, _recovery_dict()
        )[1]["content"]
        assert "分段速度：前半程 21.2 km/h → 后半程 19.5 km/h" in user
        assert "分段配速" not in user

    def test_marks_missing_details(self):
        """无逐点明细时要如实说明，避免模型臆测后半程。"""
        cardio = {
            "distance_m": 4950.0,
            "avg_pace_s_per_km": 363.6,
            "avg_speed_kmh": 9.9,
            "hr_zone_s": None,
            "has_details": False,
        }
        user = build_session_review_prompt(
            self._cardio_workout(cardio=cardio), {}, _recovery_dict()
        )[1]["content"]
        assert "逐点明细：无（仅有汇总）" in user


class TestQueryMovementHistory:
    def test_finds_recent_records_and_pr(self, session):
        day = DAY
        dates = [
            (day - timedelta(days=7), "70"),    # 2026-07-27, PR
            (day - timedelta(days=14), "60"),   # 2026-07-20
            (day - timedelta(days=35), "80"),   # 2026-06-29, 超出4周应忽略
        ]
        for d, weight in dates:
            x = make_xunji_train(
                session, d, localid=f"x{d.day}", title="背",
                movements=[{"name": "杠铃划船",
                            "sets": [{"weight": weight, "unit": "kg",
                                      "reps": "10", "done": True}]}],
            )
            g = make_garmin_activity(session, d, activity_id=f"g{d.day}")
            fuse_workout(session, d, xunji=x, garmin=g, match_status="auto_matched")

        hist = query_movement_history(session, "杠铃划船", day)

        assert hist["count"] == 2
        assert hist["pr_weight"] == 70.0
        assert len(hist["recent"]) == 2
        assert hist["recent"][0]["date"] == "2026-07-27"
        assert hist["recent"][0]["best_weight"] == 70.0

    def test_ignores_other_movements(self, session):
        day = DAY
        past = day - timedelta(days=5)
        x = make_xunji_train(
            session, past, localid="x1", title="胸",
            movements=[{"name": "卧推", "sets": [{"weight": "80", "unit": "kg", "reps": "5", "done": True}]}],
        )
        g = make_garmin_activity(session, past, activity_id="g1")
        fuse_workout(session, past, xunji=x, garmin=g, match_status="auto_matched")

        hist = query_movement_history(session, "深蹲", day)
        assert hist["count"] == 0
        assert hist["recent"] == []


class TestQueryRecoverySummary:
    def test_extracts_sleep_and_hrv(self, session):
        sleep_data = {
            "dailySleepDTO": {
                "sleepTimeInSeconds": 28800,
                "deepSleepSeconds": 5760,
            }
        }
        for i in range(7):
            d = DAY - timedelta(days=i)
            row = GarminDaily(
                date=d,
                sleep_json=json.dumps(sleep_data, ensure_ascii=False),
                hrv_status="balanced" if i == 0 else "unbalanced",
                resting_hr=58,
                stress_avg=35,
                body_battery_high=95,
                body_battery_low=15,
            )
            session.add(row)
        session.commit()

        recovery = query_recovery_summary(session, DAY)

        assert recovery["days_count"] == 7
        assert recovery["avg_sleep_hours"] == 8.0
        assert recovery["avg_deep_ratio"] == 0.2
        assert recovery["hrv_status"] == "balanced"
        assert recovery["resting_hr"] == 58
        assert recovery["stress_avg"] == 35
        assert recovery["training_readiness"] is None

    def test_weight_trend_included(self, session):
        for i, value in enumerate([73.0, 72.8, 72.4]):
            session.add(BodyMetric(date=DAY - timedelta(days=i), type="weight", value=value, unit="kg"))
        session.commit()

        recovery = query_recovery_summary(session, DAY)
        assert len(recovery["weight_trend"]) == 3
        assert recovery["weight_trend"][0]["value"] == 73.0


class TestGenerateSessionReview:
    def test_saves_ai_report_with_tokens_and_cost(self, session):
        x = make_xunji_train(session, DAY, localid="1", title="背二头", movements=[
            {"name": "引体向上", "sets": [{"weight": "0", "unit": "kg", "reps": "8", "done": True}]}
        ])
        g = make_garmin_activity(session, DAY, activity_id="g1", duration_s=3600, calories=400,
                                 avg_hr=118, max_hr=152)
        w = fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")

        # V3-4：合法输出须附 session_review_v1 评分块，否则触发重试/降级
        def fake_chat(messages):
            return {"content": (
                        "## 完成质量\n不错\n## 与历史对比\n持平\n"
                        '```json\n{"schema":"session_review_v1","score":82,'
                        '"subscores":{"completion":85,"intensity":80,"recovery_fit":82},'
                        '"one_liner":"稳定发挥"}\n```'
                    ),
                    "prompt_tokens": 100, "completion_tokens": 20}

        report = generate_session_review(session, w.id, chat_fn=fake_chat)

        assert report.type == "session_review"
        assert report.workout_id == w.id
        assert report.period_start == DAY
        assert report.model is not None
        assert report.prompt_tokens == 100
        assert report.completion_tokens == 20
        assert report.cost_estimate > 0
        assert "完成质量" in report.content_md
        assert report.score == 82

        persisted = session.get(AIReport, report.id)
        assert persisted is not None

    def test_raises_value_error_for_missing_workout(self, session):
        with pytest.raises(ValueError, match="workout 999 不存在"):
            generate_session_review(session, 999, chat_fn=lambda m: {"content": "x"})


class TestRunDailyReviews:
    def test_generates_for_all_workouts(self, session):
        for i in range(2):
            x = make_xunji_train(session, DAY, localid=str(i), title=f"训练{i}")
            g = make_garmin_activity(session, DAY, activity_id=f"g{i}")
            fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")

        def fake_chat(messages):
            return {"content": "点评", "prompt_tokens": 10, "completion_tokens": 5}

        summary = run_daily_reviews(session, DAY, chat_fn=fake_chat)

        assert summary["generated"] == 2
        assert session.query(AIReport).count() == 2

    def test_skips_existing_report(self, session):
        x = make_xunji_train(session, DAY, localid="1", title="胸")
        g = make_garmin_activity(session, DAY, activity_id="g1")
        w = fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")
        session.add(AIReport(type="session_review", workout_id=w.id,
                            period_start=DAY, period_end=DAY, content_md="已有"))
        session.commit()

        def fake_chat(messages):
            return {"content": "新点评", "prompt_tokens": 10, "completion_tokens": 5}

        summary = run_daily_reviews(session, DAY, chat_fn=fake_chat)

        assert summary["skipped"] == 1
        assert summary["generated"] == 0
        assert session.query(AIReport).count() == 1


class TestSyncIntegration:
    def test_daily_sync_triggers_ai_review(self, session, monkeypatch):
        x = make_xunji_train(session, DAY, localid="1", title="腿")
        g = make_garmin_activity(session, DAY, activity_id="g1")
        fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")
        session.commit()

        called = []

        def fake_run(session, day, chat_fn=None):
            called.append(day)
            return {"date": day.isoformat(), "generated": 1, "skipped": 0, "reports": [1]}

        monkeypatch.setattr(ai_mod, "run_daily_reviews", fake_run)
        from app.services import sync as sync_mod
        monkeypatch.setattr(sync_mod, "run_daily_reviews", fake_run)

        xunji = Mock()
        xunji.fetch_trains.return_value = []
        garmin = Mock()
        garmin.sync_activities.return_value = []
        garmin.sync_daily.return_value = Mock()

        result = daily_sync(DAY, session=session, xunji=xunji, garmin=garmin, sleep=lambda _: None)

        assert result["status"] == "success"
        assert called == [DAY]
        assert result["detail"].get("ai_reviews") == 1

    def test_daily_sync_ai_failure_does_not_fail_sync(self, session, monkeypatch):
        x = make_xunji_train(session, DAY, localid="1", title="肩")
        g = make_garmin_activity(session, DAY, activity_id="g1")
        fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")
        session.commit()

        def fake_run(*args, **kwargs):
            raise LLMError("模型超时")

        from app.services import sync as sync_mod
        monkeypatch.setattr(sync_mod, "run_daily_reviews", fake_run)

        xunji = Mock()
        xunji.fetch_trains.return_value = []
        garmin = Mock()
        garmin.sync_activities.return_value = []
        garmin.sync_daily.return_value = Mock()

        result = daily_sync(DAY, session=session, xunji=xunji, garmin=garmin, sleep=lambda _: None)

        assert result["status"] == "success"
        assert result["detail"].get("ai_reviews_failed") is True

        runs = session.query(JobRun).filter(JobRun.job_name == "ai_review").all()
        assert len(runs) == 1
        assert runs[0].status == "failed"
        assert "模型超时" in runs[0].error


# =====================================================================
# V4-1 F1：同类活动历史（garmin_only 但 tags 非空）
# =====================================================================


class TestActivityTypeZh:
    """activity_type_zh 映射函数三分支：命中/未命中/None"""

    def test_hit_returns_chinese(self):
        assert ai_mod.activity_type_zh("badminton") == "羽毛球"
        assert ai_mod.activity_type_zh("running") == "跑步"
        assert ai_mod.activity_type_zh("strength_training") == "力量训练"
        assert ai_mod.activity_type_zh("treadmill_running") == "跑步机跑步"

    def test_miss_returns_original(self):
        assert ai_mod.activity_type_zh("unknown_xyz") == "unknown_xyz"
        assert ai_mod.activity_type_zh("zumba") == "zumba"

    def test_none_or_empty_returns_unknown(self):
        assert ai_mod.activity_type_zh(None) == "未知类型"
        assert ai_mod.activity_type_zh("") == "未知类型"
        assert ai_mod.activity_type_zh("   ") == "未知类型"


class TestQueryCardioMetrics:
    """V4-11：有氧指标从 garmin_activity.raw_json.summary 回读。"""

    def test_reads_distance_speed_and_zones(self, session):
        g = make_garmin_activity(
            session, DAY, activity_id="run1", activity_type="running",
            duration_s=2220, calories=417, avg_hr=139, max_hr=156,
        )
        g.raw_json = json.dumps(
            {
                "summary": {
                    "distance": 5020.0,
                    "averageSpeed": 2.2604,
                    "hrTimeInZone_1": 180,
                    "hrTimeInZone_2": 640,
                    "hrTimeInZone_3": 980,
                    "hrTimeInZone_4": 420,
                    "hrTimeInZone_5": 0,
                }
            }
        )
        session.commit()
        workout = fuse_workout(session, DAY, garmin=g, match_status="garmin_only")

        metrics = query_cardio_metrics(session, workout)

        assert metrics is not None
        assert metrics["distance_m"] == 5020.0
        assert metrics["avg_pace_s_per_km"] == pytest.approx(442.2, abs=0.1)
        assert metrics["avg_speed_kmh"] == pytest.approx(8.1, abs=0.1)
        assert metrics["hr_zone_s"] == [180, 640, 980, 420, 0]

    def test_returns_none_without_garmin_link(self, session):
        x = make_xunji_train(session, DAY, localid="x1", title="背", movements=[])
        workout = fuse_workout(session, DAY, xunji=x, match_status="xunji_only")
        assert query_cardio_metrics(session, workout) is None

    def test_returns_none_when_summary_has_no_cardio_fields(self, session):
        g = make_garmin_activity(session, DAY, activity_id="s1")
        g.raw_json = json.dumps({"summary": {"calories": 300}})
        session.commit()
        workout = fuse_workout(session, DAY, garmin=g, match_status="garmin_only")
        assert query_cardio_metrics(session, workout) is None

    def test_reads_cadence_and_half_splits_from_details(self, session):
        """V4-12：步频（双脚口径）与前后半程配速从逐点明细算出。"""
        g = make_garmin_activity(
            session, DAY, activity_id="run2", activity_type="running",
            duration_s=1800, calories=380, avg_hr=145, max_hr=160,
        )
        descriptors = [
            {"metricsIndex": 0, "key": "directTimestamp"},
            {"metricsIndex": 1, "key": "sumDistance"},
            {"metricsIndex": 2, "key": "directHeartRate"},
        ]
        samples = []
        for i in range(31):
            # 前半程 3.0 m/s，后半程 2.5 m/s，共 4950 m / 1800 s
            distance = i * 180.0 if i <= 15 else 2700 + (i - 15) * 150.0
            hr = 140.0 if i < 15 else 150.0
            samples.append({"metrics": [float(i * 60_000), distance, hr]})
        g.raw_json = json.dumps(
            {
                "summary": {
                    "distance": 4950.0,
                    "averageSpeed": 2.75,
                    # 佳明 summary 的平均步频是单脚口径，应换算成 170
                    "averageRunningCadenceInStepsPerMinute": 85.0,
                    "maxRunningCadenceInStepsPerMinute": 182.0,
                },
                "details": {
                    "metricDescriptors": descriptors,
                    "activityDetailMetrics": samples,
                },
            }
        )
        session.commit()
        workout = fuse_workout(session, DAY, garmin=g, match_status="garmin_only")

        metrics = query_cardio_metrics(session, workout)

        assert metrics is not None
        assert metrics["has_details"] is True
        assert metrics["avg_cadence_spm"] == 170.0
        assert metrics["max_cadence_spm"] == 182.0
        assert metrics["first_half_pace_s_per_km"] == pytest.approx(333.3, abs=0.1)
        assert metrics["second_half_pace_s_per_km"] == pytest.approx(400.0, abs=0.1)
        assert metrics["first_half_hr"] == 140.0
        assert metrics["second_half_hr"] == 150.0


class TestQueryActivityHistory:
    """query_activity_history：按 Workout.tags 精确匹配 + 4 周窗口 + 软删过滤"""

    def test_filters_by_tags_and_window(self, session):
        day = DAY
        in_window_dates = [
            day - timedelta(days=3),    # 2026-07-31
            day - timedelta(days=10),   # 2026-07-24
            day - timedelta(days=20),   # 2026-07-14
        ]
        in_window_specs = [
            {"duration_s": 1800, "avg_hr": 110, "max_hr": 150, "calories": 200},
            {"duration_s": 1900, "avg_hr": 115, "max_hr": 155, "calories": 250},
            {"duration_s": 2000, "avg_hr": 120, "max_hr": 160, "calories": 300},
        ]
        for d, spec in zip(in_window_dates, in_window_specs):
            session.add(Workout(date=d, tags="badminton", **spec))
        # 窗口外（35 天前）：应忽略
        session.add(Workout(date=day - timedelta(days=35), tags="badminton",
                            duration_s=2000, calories=300, avg_hr=120, max_hr=160))
        # 其他类型：应忽略
        session.add(Workout(date=day - timedelta(days=5), tags="running",
                            duration_s=1800, calories=250, avg_hr=130, max_hr=170))
        # 软删：应忽略
        session.add(Workout(date=day - timedelta(days=7), tags="badminton",
                            duration_s=2400, calories=400, avg_hr=140, max_hr=180,
                            deleted_at=datetime(2026, 8, 1, 12, 0, 0)))
        session.commit()

        result = query_activity_history(session, "badminton", day)

        assert result["count"] == 3
        assert len(result["recent"]) == 3
        # recent 按日期倒序（最近→最远）
        assert result["recent"][0]["date"] == "2026-07-31"
        assert result["recent"][1]["date"] == "2026-07-24"
        assert result["recent"][2]["date"] == "2026-07-14"
        # 仅羽毛球明细字段
        assert result["recent"][0]["duration_s"] == 1800
        assert result["recent"][0]["avg_hr"] == 110
        # 均值（int 取整）
        expected_avg_dur = int((1800 + 1900 + 2000) / 3)  # 1900
        expected_avg_hr = int((110 + 115 + 120) / 3)      # 115
        assert result["avg_duration_s"] == expected_avg_dur
        assert result["avg_hr"] == expected_avg_hr

    def test_returns_empty_when_no_match(self, session):
        result = query_activity_history(session, "badminton", DAY)
        assert result["count"] == 0
        assert result["avg_duration_s"] is None
        assert result["avg_hr"] is None
        assert result["recent"] == []

    def test_ignores_records_with_missing_metrics(self, session):
        # duration_s / avg_hr 全部为 None 时，均值字段为 None，recent 仍有序
        for i in range(2):
            session.add(Workout(
                date=DAY - timedelta(days=3 + i), tags="tennis",
                duration_s=None, avg_hr=None, max_hr=None, calories=None,
            ))
        session.commit()
        result = query_activity_history(session, "tennis", DAY)
        assert result["count"] == 2
        assert result["avg_duration_s"] is None
        assert result["avg_hr"] is None
        assert result["avg_distance_m"] is None
        assert result["avg_pace_s_per_km"] is None
        assert len(result["recent"]) == 2

    def test_aggregates_distance_and_pace_from_garmin(self, session):
        """V4-11：有氧历史带上距离/配速，供 AI 判断跑量是否合适。"""
        for i, (days_ago, distance, duration) in enumerate(
            [(3, 5000.0, 2400), (10, 6000.0, 2880)]
        ):
            g = make_garmin_activity(
                session, DAY - timedelta(days=days_ago),
                activity_id=f"run{i}", activity_type="running", duration_s=duration,
            )
            g.raw_json = json.dumps({"summary": {"distance": distance}})
            session.commit()
            fuse_workout(
                session, DAY - timedelta(days=days_ago), garmin=g,
                match_status="garmin_only",
            )

        result = query_activity_history(session, "running", DAY)

        assert result["count"] == 2
        assert result["avg_distance_m"] == pytest.approx(5500.0, abs=0.1)
        # (2400/5000*1000 + 2880/6000*1000) / 2 = 480.0 秒/公里
        assert result["avg_pace_s_per_km"] == pytest.approx(480.0, abs=0.1)
        assert result["recent"][0]["distance_m"] == 5000.0
        assert result["recent"][0]["avg_pace_s_per_km"] == pytest.approx(480.0, abs=0.1)


class TestBuildPromptActivityHistory:
    """build_session_review_prompt：garmin_only 注入同类活动历史段的契约"""

    def _garmin_only_workout(self):
        return {
            "date": "2026-08-03",
            "title": "午休羽毛球",
            "tags": "badminton",
            "duration_s": 1800,
            "calories": 230,
            "avg_hr": 120,
            "max_hr": 150,
            "movements": [],
        }

    def _activity_history(self, count=3):
        return {
            "count": count,
            "avg_duration_s": 1900,
            "avg_hr": 115,
            "recent": [
                {"date": "2026-07-31", "duration_s": 1800, "avg_hr": 110,
                 "max_hr": 150, "calories": 200},
                {"date": "2026-07-24", "duration_s": 1900, "avg_hr": 115,
                 "max_hr": 155, "calories": 250},
            ][:count] if count > 0 else [],
        }

    def test_garmin_only_injects_activity_history_section(self):
        w = self._garmin_only_workout()
        ah = self._activity_history(count=3)
        messages = build_session_review_prompt(
            w, {}, _recovery_dict(), activity_history=ah
        )
        user = messages[1]["content"]
        # 新段标题：含中文映射名
        assert "近4周同类活动（羽毛球）历史" in user
        assert "出现次数：3" in user
        # 平均时长走 _format_duration：1900/60=31 → "31 分钟"
        assert "平均时长：31 分钟" in user
        assert "平均心率：115 bpm" in user
        # 旧段必须被替换掉（不能同时存在两段）
        assert "近4周同动作历史" not in user
        # 活动类型也走中文映射（不是 typeKey）
        assert "活动类型：羽毛球" in user
        assert "活动类型：badminton" not in user
        # 明细：单项为 None 的片段省略
        assert "2026-07-31：时长 30 分钟" in user
        assert "平均心率 110 bpm" in user
        assert "最大心率 150 bpm" in user
        assert "热量 200 千卡" in user
        # recovery 段保持不变（验证分支不影响后续节）
        assert "近7天恢复数据" in user
        assert "平均睡眠时长：7.2 小时" in user

    def test_count_zero_renders_no_records_message(self):
        w = self._garmin_only_workout()
        ah = self._activity_history(count=0)
        messages = build_session_review_prompt(
            w, {}, _recovery_dict(), activity_history=ah
        )
        user = messages[1]["content"]
        assert "近4周同类活动（羽毛球）历史" in user
        assert "近4周无同类活动记录" in user
        # 不应出现次数/明细行
        assert "出现次数：0" not in user
        assert "平均时长：" not in user
        assert "最近记录：" not in user

    def test_no_movements_without_activity_history_falls_back(self):
        """无 movements 且 activity_history 未传入：沿用旧逻辑（向后兼容）。"""
        w = _workout_dict(movements=[], tags="badminton")
        messages = build_session_review_prompt(w, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "近4周同动作历史" in user
        assert "近4周无同动作历史数据" in user
        assert "近4周同类活动" not in user

    def test_movements_present_unchanged_prompt_structure(self):
        """回归红线：有 movements 时 prompt 逐字节保持除 tags 行外一致。"""
        w = _workout_dict()
        messages = build_session_review_prompt(
            w, _history_dict(), _recovery_dict()
        )
        user = messages[1]["content"]
        # tags 行走中文映射
        assert "活动类型：力量训练" in user
        assert "活动类型：strength_training" not in user
        # 旧历史段原样保留
        assert "近4周同动作历史" in user
        assert "个人纪录（PR）重量：5.0 kg" in user
        # 不应注入同类活动段
        assert "近4周同类活动" not in user

    def test_recent_omits_none_fields(self):
        """明细行：duration_s/avg_hr/max_hr/calories 任一为 None 时省略该片段。"""
        w = self._garmin_only_workout()
        ah = {
            "count": 1,
            "avg_duration_s": 1800,
            "avg_hr": 120,
            "recent": [
                {"date": "2026-07-31", "duration_s": 1800, "avg_hr": None,
                 "max_hr": None, "calories": 250},
            ],
        }
        messages = build_session_review_prompt(
            w, {}, _recovery_dict(), activity_history=ah
        )
        user = messages[1]["content"]
        line = next(
            (ln for ln in user.splitlines() if ln.startswith("  - 2026-07-31")),
            None,
        )
        assert line is not None
        assert "时长 30 分钟" in line
        assert "热量 250 千卡" in line
        assert "平均心率" not in line
        assert "最大心率" not in line


# =====================================================================
# V4-2 F2：动作级 exetype 语义渲染 + 有效负荷折算 + 历史分组统计
# =====================================================================


class TestExetypeRendering:
    """V4-2 F2：build_session_review_prompt 动作组次段——exetype 三分支渲染"""

    def test_help_renders_with_assist_prefix(self):
        wd = _workout_dict(movements=[
            {"name": "引体向上", "exetype": "help",
             "sets": [{"weight": 75, "unit": "kg", "reps": 8, "done": True}]},
        ])
        messages = build_session_review_prompt(wd, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "辅助 75kg × 8" in user
        # help 不应被误标为负重（双向防护）
        assert "负重 +75" not in user

    def test_plus_weight_renders_with_weight_prefix(self):
        wd = _workout_dict(movements=[
            {"name": "引体向上", "exetype": "plus_weight",
             "sets": [{"weight": 80, "unit": "kg", "reps": 6, "done": True}]},
        ])
        messages = build_session_review_prompt(wd, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "负重 +80kg × 6" in user
        assert "辅助 80" not in user

    def test_no_exetype_renders_plain(self):
        """无 exetype 时渲染与 V4-1 完全一致（回归红线）。"""
        wd = _workout_dict(movements=[
            {"name": "杠铃划船",
             "sets": [{"weight": 60, "unit": "kg", "reps": 10, "done": True}]},
        ])
        messages = build_session_review_prompt(wd, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "60kg × 10" in user
        assert "辅助 60" not in user
        assert "负重 +60" not in user


class TestExetypeEffectiveLoad:
    """V4-2 F2：有效负荷折算（body_weight ∓ weight）"""

    def test_help_with_body_weight_effective_load(self):
        wd = _workout_dict(
            body_weight=72.4,
            movements=[
                {"name": "引体向上", "exetype": "help",
                 "sets": [{"weight": 75, "unit": "kg", "reps": 8, "done": True}]},
            ],
        )
        messages = build_session_review_prompt(wd, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "辅助 75kg × 8" in user
        # 有效负荷 = 72.4 - 75 = -2.6
        assert "（有效负荷 -2.6kg）" in user

    def test_plus_weight_with_body_weight_effective_load(self):
        wd = _workout_dict(
            body_weight=72.4,
            movements=[
                {"name": "引体向上", "exetype": "plus_weight",
                 "sets": [{"weight": 80, "unit": "kg", "reps": 6, "done": True}]},
            ],
        )
        messages = build_session_review_prompt(wd, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "负重 +80kg × 6" in user
        # 有效负荷 = 72.4 + 80 = 152.4
        assert "（有效负荷 152.4kg）" in user

    def test_no_body_weight_keeps_semantic_omits_load(self):
        """无 body_weight 时降级：有语义前缀但无折算（不报错不造数）。"""
        wd = _workout_dict(movements=[
            {"name": "引体向上", "exetype": "help",
             "sets": [{"weight": 75, "unit": "kg", "reps": 8, "done": True}]},
            {"name": "引体向上", "exetype": "plus_weight",
             "sets": [{"weight": 80, "unit": "kg", "reps": 6, "done": True}]},
        ])
        messages = build_session_review_prompt(wd, {}, _recovery_dict())
        user = messages[1]["content"]
        assert "辅助 75kg × 8" in user
        assert "负重 +80kg × 6" in user
        assert "有效负荷" not in user


class TestQueryExetypeGroupedHistory:
    """V4-2 F2：query_movement_history 按 exetype 分组统计——辅助不污染负重 PR"""

    def _make_history(self, session):
        day = DAY
        specs = [
            (day - timedelta(days=7), "help", "90"),
            (day - timedelta(days=14), "plus_weight", "80"),
            (day - timedelta(days=21), "", "60"),
        ]
        for d, exetype, weight in specs:
            mv_dict = {
                "name": "引体向上",
                "sets": [{"weight": weight, "unit": "kg", "reps": "8", "done": True}],
            }
            if exetype:
                mv_dict["exetype"] = exetype
            x = make_xunji_train(
                session, d, localid=f"x{d.day}", title="背", movements=[mv_dict],
            )
            g = make_garmin_activity(session, d, activity_id=f"g{d.day}")
            fuse_workout(session, d, xunji=x, garmin=g, match_status="auto_matched")

    def test_default_group_excludes_help_and_plus_weight(self, session):
        self._make_history(session)
        hist = query_movement_history(session, "引体向上", DAY)
        assert hist["exetype"] == ""
        assert hist["count"] == 1
        assert hist["pr_weight"] == 60.0
        assert len(hist["recent"]) == 1
        assert hist["recent"][0]["best_weight"] == 60.0

    def test_help_group_pr_not_polluted_by_plus_weight(self, session):
        self._make_history(session)
        hist = query_movement_history(session, "引体向上", DAY, exetype="help")
        assert hist["exetype"] == "help"
        assert hist["count"] == 1
        # 90kg 不混入，且 80（负重）也不混入
        assert hist["pr_weight"] == 90.0
        assert len(hist["recent"]) == 1
        assert hist["recent"][0]["best_weight"] == 90.0

    def test_plus_weight_group_pr_not_polluted_by_help(self, session):
        self._make_history(session)
        hist = query_movement_history(session, "引体向上", DAY, exetype="plus_weight")
        assert hist["exetype"] == "plus_weight"
        assert hist["count"] == 1
        # 80kg 是本组 PR；90（辅助）不混入
        assert hist["pr_weight"] == 80.0
        assert len(hist["recent"]) == 1
        assert hist["recent"][0]["best_weight"] == 80.0


class TestExetypeHistoryEffectiveLoad:
    """V4-2 F2：历史明细 effective_load 折算（含/不含体重记录）"""

    def test_help_records_have_effective_load(self, session):
        day = DAY
        past = day - timedelta(days=7)
        x = make_xunji_train(
            session, past, localid="x1", title="背",
            movements=[{
                "name": "引体向上", "exetype": "help",
                "sets": [{"weight": "90", "unit": "kg", "reps": "6", "done": True}],
            }],
        )
        g = make_garmin_activity(session, past, activity_id="g1")
        fuse_workout(session, past, xunji=x, garmin=g, match_status="auto_matched")
        # 当天体重 70kg → 有效负荷 = 70 - 90 = -20
        session.add(BodyMetric(date=past, type="weight", value=70.0, unit="kg"))
        session.commit()

        hist = query_movement_history(session, "引体向上", day, exetype="help")
        assert len(hist["recent"]) == 1
        assert hist["recent"][0]["effective_load"] == -20.0

    def test_plus_weight_records_have_effective_load(self, session):
        day = DAY
        past = day - timedelta(days=7)
        x = make_xunji_train(
            session, past, localid="x1", title="背",
            movements=[{
                "name": "引体向上", "exetype": "plus_weight",
                "sets": [{"weight": "20", "unit": "kg", "reps": "5", "done": True}],
            }],
        )
        g = make_garmin_activity(session, past, activity_id="g1")
        fuse_workout(session, past, xunji=x, garmin=g, match_status="auto_matched")
        session.add(BodyMetric(date=past, type="weight", value=72.0, unit="kg"))
        session.commit()

        hist = query_movement_history(session, "引体向上", day, exetype="plus_weight")
        assert len(hist["recent"]) == 1
        # 72 + 20 = 92
        assert hist["recent"][0]["effective_load"] == 92.0

    def test_effective_load_none_when_no_body_metric(self, session):
        day = DAY
        past = day - timedelta(days=7)
        x = make_xunji_train(
            session, past, localid="x1", title="背",
            movements=[{
                "name": "引体向上", "exetype": "help",
                "sets": [{"weight": "90", "unit": "kg", "reps": "6", "done": True}],
            }],
        )
        g = make_garmin_activity(session, past, activity_id="g1")
        fuse_workout(session, past, xunji=x, garmin=g, match_status="auto_matched")
        # 不加体重记录

        hist = query_movement_history(session, "引体向上", day, exetype="help")
        assert len(hist["recent"]) == 1
        assert hist["recent"][0]["effective_load"] is None

    def test_default_group_effective_load_always_none(self, session):
        """普通组（exetype=""）effective_load 始终为 None，不调体重查询。"""
        day = DAY
        past = day - timedelta(days=7)
        x = make_xunji_train(
            session, past, localid="x1", title="背",
            movements=[{
                "name": "引体向上",
                "sets": [{"weight": "60", "unit": "kg", "reps": "10", "done": True}],
            }],
        )
        g = make_garmin_activity(session, past, activity_id="g1")
        fuse_workout(session, past, xunji=x, garmin=g, match_status="auto_matched")
        session.add(BodyMetric(date=past, type="weight", value=72.0, unit="kg"))
        session.commit()

        hist = query_movement_history(session, "引体向上", day)
        assert len(hist["recent"]) == 1
        assert hist["recent"][0]["effective_load"] is None


class TestExetypeIntegration:
    """V4-2 F2：generate_session_review 集成——同名动作多 exetype 分段渲染"""

    def test_separate_history_sections_for_same_name_different_exetype(self, session):
        x = make_xunji_train(
            session, DAY, localid="1", title="背",
            movements=[
                {"name": "引体向上", "exetype": "help",
                 "sets": [{"weight": "75", "unit": "kg", "reps": "8", "done": True}]},
                {"name": "引体向上", "exetype": "plus_weight",
                 "sets": [{"weight": "80", "unit": "kg", "reps": "6", "done": True}]},
            ],
        )
        g = make_garmin_activity(
            session, DAY, activity_id="g1",
            duration_s=3600, calories=400, avg_hr=118, max_hr=152,
        )
        w = fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")
        # 加当天体重，使 help 折算：72.4 - 75 = -2.6
        session.add(BodyMetric(date=DAY, type="weight", value=72.4, unit="kg"))
        session.commit()

        captured = []

        def fake_chat(messages):
            captured.append(messages)
            return {
                "content": (
                    "## 完成质量\n不错\n## 与历史对比\n持平\n"
                    '```json\n{"schema":"session_review_v1","score":82,'
                    '"subscores":{"completion":85,"intensity":80,"recovery_fit":82},'
                    '"one_liner":"稳定发挥"}\n```'
                ),
                "prompt_tokens": 100, "completion_tokens": 20,
            }

        generate_session_review(session, w.id, chat_fn=fake_chat)

        assert captured, "chat_fn 未被调用"
        user_msg = captured[0][1]["content"]
        # 两个独立小节：辅助 vs 负重
        assert "## 引体向上（辅助）" in user_msg
        assert "## 引体向上（负重）" in user_msg
        # help 渲染含「辅助」语义
        assert "辅助 75kg × 8" in user_msg
        # plus_weight 渲染含「负重 +」语义
        assert "负重 +80kg × 6" in user_msg
        # 有效负荷折算（72.4 - 75 = -2.6）
        assert "（有效负荷 -2.6kg）" in user_msg
        # 有效负荷折算（72.4 + 80 = 152.4）
        assert "（有效负荷 152.4kg）" in user_msg

    def test_pr_not_polluted_by_other_exetype(self, session):
        """同名动作：历史中同时存在 help=90 与 plus_weight=80 时，
        负重小节的 PR 只展示 80，不被 90 污染。"""
        day = DAY
        # 历史：30 天前 +7 天前 各造一条
        for i, (exetype, weight) in enumerate(
            [("help", "90"), ("plus_weight", "80")]
        ):
            d = day - timedelta(days=7 * (i + 1))
            x = make_xunji_train(
                session, d, localid=f"x{i}", title="背",
                movements=[{
                    "name": "引体向上", "exetype": exetype,
                    "sets": [{"weight": weight, "unit": "kg", "reps": "5", "done": True}],
                }],
            )
            g = make_garmin_activity(session, d, activity_id=f"g{i}")
            fuse_workout(session, d, xunji=x, garmin=g, match_status="auto_matched")

        # 本次：只做 plus_weight 的训练
        x = make_xunji_train(
            session, DAY, localid="today", title="背",
            movements=[{
                "name": "引体向上", "exetype": "plus_weight",
                "sets": [{"weight": "82", "unit": "kg", "reps": "5", "done": True}],
            }],
        )
        g = make_garmin_activity(
            session, DAY, activity_id="gtoday",
            duration_s=3600, calories=400, avg_hr=118, max_hr=152,
        )
        w = fuse_workout(session, DAY, xunji=x, garmin=g, match_status="auto_matched")
        session.commit()

        captured = []

        def fake_chat(messages):
            captured.append(messages)
            return {
                "content": (
                    "## 完成质量\n不错\n## 与历史对比\n持平\n"
                    '```json\n{"schema":"session_review_v1","score":82,'
                    '"subscores":{"completion":85,"intensity":80,"recovery_fit":82},'
                    '"one_liner":"稳定发挥"}\n```'
                ),
                "prompt_tokens": 100, "completion_tokens": 20,
            }

        generate_session_review(session, w.id, chat_fn=fake_chat)

        user_msg = captured[0][1]["content"]
        # 只存在负重小节（因为本次训练是 plus_weight）
        assert "## 引体向上（负重）" in user_msg
        # PR 行文案：负重组使用「PR 负重：+80.0」（80.0 是 PR），不被 help 90 污染
        assert "个人纪录（PR）负重：+80.0 kg" in user_msg
        # 不应出现 90
        assert "+90" not in user_msg
        assert "90 kg" not in user_msg


class TestExetypePromptHistoryRendering:
    """V4-2 F2：build_session_review_prompt 历史段——exetype 分支渲染"""

    def test_help_history_pr_line_uses_assist_phrase(self):
        """help 组 PR 行使用「最大辅助重量」文案，不混用「个人纪录（PR）重量」。"""
        history = {
            "引体向上（辅助）": {
                "exetype": "help",
                "count": 1,
                "pr_weight": 90.0,
                "recent": [
                    {"date": "2026-07-27", "best_weight": 90.0, "best_reps": 6,
                     "total_volume": 540.0, "sets_count": 1, "effective_load": -20.0},
                ],
            }
        }
        messages = build_session_review_prompt(_workout_dict(), history, _recovery_dict())
        user = messages[1]["content"]
        assert "最大辅助重量：90.0 kg" in user
        assert "辅助重量越大越省力，勿与负重直接比较" in user
        assert "个人纪录（PR）重量：" not in user
        # recent 行加语义 + 有效负荷
        assert "最佳 辅助 90.0kg × 6" in user
        assert "（有效负荷 -20.0kg）" in user

    def test_plus_weight_history_pr_line_uses_plus_phrase(self):
        history = {
            "引体向上（负重）": {
                "exetype": "plus_weight",
                "count": 1,
                "pr_weight": 80.0,
                "recent": [
                    {"date": "2026-07-27", "best_weight": 80.0, "best_reps": 5,
                     "total_volume": 400.0, "sets_count": 1, "effective_load": 152.4},
                ],
            }
        }
        messages = build_session_review_prompt(_workout_dict(), history, _recovery_dict())
        user = messages[1]["content"]
        assert "个人纪录（PR）负重：+80.0 kg" in user
        assert "个人纪录（PR）重量：80" not in user
        assert "最佳 负重 +80.0kg × 5" in user
        assert "（有效负荷 152.4kg）" in user

    def test_default_history_unchanged(self):
        """普通组历史段渲染与 V4-1 完全一致。"""
        history = _history_dict()
        messages = build_session_review_prompt(_workout_dict(), history, _recovery_dict())
        user = messages[1]["content"]
        assert "个人纪录（PR）重量：5.0 kg" in user
        assert "最大辅助重量" not in user
        assert "PR 负重" not in user
        assert "最佳 0.0kg × 10" in user  # 普通组 recent 原样

    def test_normalize_exetype_utility(self):
        from app.services.ai import _normalize_exetype
        assert _normalize_exetype(None) == ""
        assert _normalize_exetype("") == ""
        assert _normalize_exetype("  ") == ""
        assert _normalize_exetype("help") == "help"
        assert _normalize_exetype("plus_weight") == "plus_weight"
        assert _normalize_exetype(" help ") == "help"

    def test_query_body_weight_returns_latest_on_or_before_day(self, session):
        from app.services.ai import query_body_weight
        day = DAY
        # day 之前 1 天 + 2 天前各一条体重记录
        session.add(BodyMetric(date=day - timedelta(days=1), type="weight",
                                value=71.5, unit="kg"))
        session.add(BodyMetric(date=day - timedelta(days=2), type="weight",
                                value=72.0, unit="kg"))
        session.add(BodyMetric(date=day + timedelta(days=1), type="weight",
                                value=99.0, unit="kg"))
        session.commit()
        # 取 day 当天或最近一次（≤ day）→ 71.5
        assert query_body_weight(session, day) == 71.5

    def test_query_body_weight_none_when_no_record(self, session):
        from app.services.ai import query_body_weight
        assert query_body_weight(session, DAY) is None


# ---------- V5-2：memory_section 字节级一致纪律 ----------


class TestMemorySectionByteIdentical:
    """V5-2：memory_section='' 时与原版逐字节一致；非空时追加到 user 末尾。"""

    def test_build_session_review_prompt_empty_memory_section_byte_identical(self):
        workout = _workout_dict()
        history = _history_dict()
        recovery = _recovery_dict()
        out = build_session_review_prompt(workout, history, recovery)
        out2 = build_session_review_prompt(workout, history, recovery, memory_section="")
        assert out == out2
        out3 = build_session_review_prompt(workout, history, recovery, memory_section=None)
        assert out == out3

    def test_build_session_review_prompt_with_memory_section(self):
        workout = _workout_dict()
        history = _history_dict()
        recovery = _recovery_dict()
        mem = "## 记忆\n- 须记"
        out = build_session_review_prompt(
            workout, history, recovery, memory_section=mem
        )
        user_msg = out[1]["content"]
        assert mem in user_msg
        assert user_msg.endswith(mem)
        base_user = build_session_review_prompt(workout, history, recovery)[1]["content"]
        assert user_msg[: len(base_user)] == base_user

    def test_build_next_advice_prompt_empty_memory_section_byte_identical(self):
        from app.services.ai import build_next_advice_prompt

        workout = _workout_dict()
        plan_day = {
            "plan_ref": "platform:1",
            "plan_name": "计划",
            "date": "2026-08-05",
            "movements": [{"name": "引体向上", "sets": [{"weight": 0, "reps": 8}]}],
        }
        recovery = {"days_count": 3, "avg_sleep_hours": 7.0}
        names = ("引体向上", "杠铃划船")
        out = build_next_advice_prompt(workout, plan_day, recovery, names)
        out2 = build_next_advice_prompt(
            workout, plan_day, recovery, names, memory_section=""
        )
        assert out == out2

    def test_build_next_advice_prompt_with_memory_section(self):
        from app.services.ai import build_next_advice_prompt

        workout = _workout_dict()
        plan_day = {
            "plan_ref": "platform:1",
            "plan_name": "计划",
            "date": "2026-08-05",
            "movements": [{"name": "引体向上", "sets": [{"weight": 0, "reps": 8}]}],
        }
        recovery = {"days_count": 3, "avg_sleep_hours": 7.0}
        names = ("引体向上", "杠铃划船")
        mem = "## 记忆\n- 须记"
        out = build_next_advice_prompt(
            workout, plan_day, recovery, names, memory_section=mem
        )
        user_msg = out[1]["content"]
        assert user_msg.endswith(mem)
        base_user = build_next_advice_prompt(workout, plan_day, recovery, names)[1][
            "content"
        ]
        assert user_msg[: len(base_user)] == base_user

    def test_build_weekly_prompt_empty_memory_section_byte_identical(self):
        from app.services.ai import build_weekly_prompt

        summary = {
            "start": "2026-08-03",
            "end": "2026-08-09",
            "workout_count": 2,
            "training_days": 2,
            "total_volume_kg": 1000.0,
            "total_duration_s": 7200,
            "total_calories": 600,
            "part_distribution": [{"part": "胸", "sets": 4, "volume_kg": 500.0}],
            "workouts": [],
        }
        recovery = {"days_count": 3, "avg_sleep_hours": 7.0, "hrv_status": "balanced"}
        out = build_weekly_prompt(summary, recovery, [], None)
        out2 = build_weekly_prompt(summary, recovery, [], None, memory_section="")
        assert out == out2

    def test_build_weekly_prompt_with_memory_section(self):
        from app.services.ai import build_weekly_prompt

        summary = {
            "start": "2026-08-03",
            "end": "2026-08-09",
            "workout_count": 2,
            "training_days": 2,
            "total_volume_kg": 1000.0,
            "total_duration_s": 7200,
            "total_calories": 600,
            "part_distribution": [{"part": "胸", "sets": 4, "volume_kg": 500.0}],
            "workouts": [],
        }
        recovery = {"days_count": 3, "avg_sleep_hours": 7.0, "hrv_status": "balanced"}
        mem = "## 记忆\n- 须记"
        out = build_weekly_prompt(summary, recovery, [], None, memory_section=mem)
        user_msg = out[1]["content"]
        assert user_msg.endswith(mem)
        base_user = build_weekly_prompt(summary, recovery, [], None)[1]["content"]
        assert user_msg[: len(base_user)] == base_user

    def test_build_monthly_prompt_empty_memory_section_byte_identical(self):
        from app.services.ai import build_monthly_prompt

        summary = {
            "start": "2026-08-01",
            "end": "2026-08-31",
            "workout_count": 8,
            "training_days": 8,
            "total_volume_kg": 8000.0,
            "total_duration_s": 28800,
            "total_calories": 2400,
            "part_distribution": [{"part": "腿", "sets": 10, "volume_kg": 3000.0}],
            "workouts": [],
        }
        plan = {
            "planned_days": 0,
            "completed_days": 0,
            "rate": None,
            "missed_dates": [],
            "plan_name": None,
        }
        body = {"weight": None, "bodyfat": None}
        recovery = {"days_count": 7, "avg_sleep_hours": 7.0}
        out = build_monthly_prompt(summary, plan, body, recovery)
        out2 = build_monthly_prompt(
            summary, plan, body, recovery, memory_section=""
        )
        assert out == out2

    def test_build_monthly_prompt_with_memory_section(self):
        from app.services.ai import build_monthly_prompt

        summary = {
            "start": "2026-08-01",
            "end": "2026-08-31",
            "workout_count": 8,
            "training_days": 8,
            "total_volume_kg": 8000.0,
            "total_duration_s": 28800,
            "total_calories": 2400,
            "part_distribution": [{"part": "腿", "sets": 10, "volume_kg": 3000.0}],
            "workouts": [],
        }
        plan = {
            "planned_days": 0,
            "completed_days": 0,
            "rate": None,
            "missed_dates": [],
            "plan_name": None,
        }
        body = {"weight": None, "bodyfat": None}
        recovery = {"days_count": 7, "avg_sleep_hours": 7.0}
        mem = "## 记忆\n- 须记"
        out = build_monthly_prompt(
            summary, plan, body, recovery, memory_section=mem
        )
        user_msg = out[1]["content"]
        assert user_msg.endswith(mem)
        base_user = build_monthly_prompt(summary, plan, body, recovery)[1]["content"]
        assert user_msg[: len(base_user)] == base_user


# ---------- V5-3：generator 注入 l3 ----------


class TestGeneratorInjectsL3:
    """V5-3：session_review / weekly 路径把 query_longterm_stats 结果传入 memory 段。"""

    def test_generate_session_review_includes_l3(self, session):
        from unittest.mock import patch

        from app.services.coach_memory import build_memory_section as real_bms

        day = DAY
        x = make_xunji_train(
            session,
            day,
            localid="l3-sr",
            title="胸",
            movements=[
                {
                    "name": "卧推",
                    "sets": [{"weight": "60", "unit": "kg", "reps": "8", "done": True}],
                }
            ],
        )
        g = make_garmin_activity(session, day, activity_id="g-l3-sr")
        w = fuse_workout(session, day, xunji=x, garmin=g, match_status="auto_matched")

        l3_payload = {"训练频率": "2 次/周（24 个训练日，共 12 周）", "总容量": "5000 kg（40 次有效组）"}
        captured = {}

        def spy_bms(l1, l2, l3=None):
            captured["l3"] = l3
            return real_bms(l1, l2, l3)

        def fake_chat(messages):
            return {
                "content": (
                    "## 完成质量\nok\n## 与历史对比\nok\n"
                    "## 恢复评估\nok\n## 注意事项\nok\n\n"
                    "```json\n"
                    '{"schema":"session_review_v1","score":80,'
                    '"subscores":{"completion":80,"intensity":80,"recovery_fit":80},'
                    '"one_liner":"不错"}\n```'
                ),
                "prompt_tokens": 1,
                "completion_tokens": 1,
            }

        with patch(
            "app.services.longterm_stats.query_longterm_stats",
            return_value=l3_payload,
        ), patch(
            "app.services.memory_distill.build_memory_section",
            side_effect=spy_bms,
        ):
            generate_session_review(session, w.id, chat_fn=fake_chat)

        assert captured.get("l3") == l3_payload
        assert captured["l3"]  # 非空 dict

    def test_weekly_review_includes_l3(self, session):
        from unittest.mock import patch

        from app.services.ai import generate_weekly_review
        from app.services.coach_memory import build_memory_section as real_bms

        l3_payload = {
            "训练频率": "3 次/周（36 个训练日，共 12 周）",
            "总容量": "12000 kg（100 次有效组）",
            "部位分布": "胸 5000 kg / 腿 4000 kg",
            "平均时长": "60 分钟/次",  # period 路径应过滤掉
        }
        captured = {}

        def spy_bms(l1, l2, l3=None):
            captured["l3"] = l3
            return real_bms(l1, l2, l3)

        def fake_chat(messages):
            return {
                "content": "## 周复盘\nok",
                "prompt_tokens": 1,
                "completion_tokens": 1,
            }

        with patch(
            "app.services.longterm_stats.query_longterm_stats",
            return_value=l3_payload,
        ), patch(
            "app.services.memory_distill.build_memory_section",
            side_effect=spy_bms,
        ):
            generate_weekly_review(session, DAY, chat_fn=fake_chat)

        assert captured.get("l3") is not None
        assert captured["l3"]
        assert "训练频率" in captured["l3"]
        assert "总容量" in captured["l3"]
        assert "部位分布" in captured["l3"]
        assert "平均时长" not in captured["l3"]  # weekly 仅三项
