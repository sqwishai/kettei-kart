import json
import math

import pytest

from kettei_kart import analysis
from kettei_kart.actions import ACTION_TICKS, OUTCOMES
from kettei_kart.analysis import (
    all_onsets,
    analyze,
    analyze_run,
    confidence,
    format_report,
    lead_up,
    onsets,
    rescue_check,
    threshold_table,
    trouble_labels,
    validate_rows,
)
from kettei_kart.metrics import driving_metrics


def probabilities(top1=0.9, rescue=None):
    """'straight' wins with top1; the remainder is shared by the other controls."""
    others = [name for name in OUTCOMES if name != "straight"]
    values = dict.fromkeys(OUTCOMES, 0.0)
    values["straight"] = top1
    if rescue is not None:
        values["rescue"] = rescue
        others.remove("rescue")
    rest = (1 - top1 - (rescue or 0)) / len(others)
    for name in others:
        values[name] = rest
    return values


def trace(
    n,
    *,
    speed=10.0,
    on_road=True,
    distance=None,
    location=None,
    top1=0.9,
    rescue=None,
    action="straight",
):
    """Build n valid rows; any argument may be a list giving one value per row.

    The default location moves 1 m along x per decision, so it never jumps.
    """

    def at(value, i):
        return value[i] if isinstance(value, list) else value

    return [
        {
            "step": i,
            "tick": (i + 1) * ACTION_TICKS,
            "action": at(action, i),
            "probabilities": probabilities(at(top1, i), at(rescue, i)),
            "evaluator": {
                "distance": float(i) if distance is None else at(distance, i),
                "on_road": at(on_road, i),
                "speed": at(speed, i),
                "finished": False,
                "location": [float(i), 0.0, 0.0] if location is None else at(location, i),
            },
        }
        for i in range(n)
    ]


def test_confidence_measures_top1_margin_and_normalized_entropy():
    certain = confidence({**dict.fromkeys(OUTCOMES, 0.0), "straight": 1.0})
    assert certain == {"top1": 1.0, "margin": 1.0, "entropy": 0.0}
    uniform = confidence(dict.fromkeys(OUTCOMES, 1 / len(OUTCOMES)))
    assert uniform["margin"] == pytest.approx(0)
    assert uniform["entropy"] == pytest.approx(1)
    split = confidence({**dict.fromkeys(OUTCOMES, 0.0), "left": 0.5, "right": 0.5})
    assert split["entropy"] == pytest.approx(math.log(2) / math.log(9))


def test_off_road_label_and_onsets():
    on_road = [True, False, False, True, False, True]
    labels, _ = trouble_labels(trace(6, on_road=on_road))
    assert labels["off_road"] == [not value for value in on_road]
    assert onsets(labels["off_road"]) == [1, 4]


def test_near_stop_requires_one_game_second_like_driving_metrics():
    speeds = [0] * 4 + [2] * 3 + [0] * 5 + [10] * 2 + [-0.5] * 6 + [3]
    rows = trace(len(speeds), speed=speeds)
    near_stop = trouble_labels(rows)[0]["near_stop"]
    assert near_stop == [False] * 7 + [True] * 5 + [False] * 2 + [True] * 6 + [False]
    assert onsets(near_stop) == [7, 14]
    seconds = sum(near_stop) * analysis.ACTION_SECONDS
    assert seconds == pytest.approx(driving_metrics(rows)["prolonged_nearly_stationary_seconds"])


def test_reversing_compares_consecutive_distances_only():
    distance = [5.0, 6.0, 5.5, 5.0, 5.0, 7.0, 6.9]
    reversing = trouble_labels(trace(7, distance=distance))[0]["reversing"]
    assert reversing == [False, False, True, True, False, False, True]
    assert onsets(reversing) == [2, 6]


def test_slow_genuine_reverse_is_kept_as_reversing():
    # Reversing at 2 m/s: each decision loses 0.4 m, within 2 * 0.2 + margin.
    distance = [10.0, 11.0, 10.6, 10.2, 9.8, 9.4, 9.0]
    speed = [5.0, 5.0, -2.0, -2.0, -2.0, -2.0, -2.0]
    labels, _ = trouble_labels(trace(7, distance=distance, speed=speed))
    assert labels["reversing"] == [False, False, True, True, True, True, True]
    assert onsets(labels["reversing"]) == [2]
    assert not any(labels["distance_jump"])


def test_off_road_drivable_fall_is_not_reversing():
    distance = [10.0, 13.0, 12.0, 11.0, 14.0, 13.0, 12.0]
    # Off the road at both decisions (2, 3), and on only one side of a fall (5, 6).
    on_road = [True, False, False, False, True, False, True]
    labels, _ = trouble_labels(trace(7, distance=distance, on_road=on_road, speed=15.0))
    assert not any(labels["reversing"])
    assert not any(labels["distance_jump"])
    assert labels["off_road"] == [not value for value in on_road]


def test_on_road_wrong_way_drive_is_still_reversing():
    # Like olivermath seed 302, steps 272-288: driving the wrong way on the road at
    # 8-17 m/s, with one fall 2.0 m beyond the speed allowance on a curve.
    speed = [8.4, 9.8, 11.0, 12.2, 13.3, 14.3, 15.1, 15.9, 16.7, 17.4]
    distance = [100.0]
    for i in range(1, len(speed)):
        fall = max(speed[i - 1], speed[i]) * analysis.ACTION_SECONDS
        distance.append(distance[-1] - fall - (2.0 if i == 6 else 0.0))
    labels, _ = trouble_labels(trace(len(speed), distance=distance, speed=speed))
    assert labels["reversing"] == [False] + [True] * (len(speed) - 1)
    assert onsets(labels["reversing"]) == [1]
    assert not any(labels["distance_jump"])


def test_large_distance_drop_at_speed_is_a_distance_jump_not_reversing():
    # 42 m lost in one decision at 15 m/s, where driving covers about 3 m.
    distance = [100.0, 103.0, 61.0, 64.0, 67.0]
    labels, _ = trouble_labels(trace(5, distance=distance, speed=15.0))
    assert labels["distance_jump"] == [False, False, True, False, False]
    assert not any(labels["reversing"])
    report = analyze(trace(5, distance=distance, speed=15.0))
    assert report["labels"]["reversing"]["onsets"] == 0
    jumps = report["distance_jumps"]
    assert (jumps["count"], jumps["steps"], jumps["in_rescue_recovery"]) == (1, [2], 0)
    assert jumps["margin_metres"] == analysis.DISTANCE_JUMP_MARGIN_METRES
    assert "1 distance jump (distance fell more than speed x 0.2 s + 2.2 m" in format_report(report)
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize(("extra", "is_jump"), [(0.0, False), (0.01, True)])
def test_distance_jump_boundary_is_speed_allowance_plus_margin(extra, is_jump):
    # Speeds 10 then 15 m/s: the larger, 15 m/s, allows 3 m of driving plus the margin.
    drop = 15.0 * analysis.ACTION_SECONDS + analysis.DISTANCE_JUMP_MARGIN_METRES + extra
    rows = trace(2, distance=[drop, 0.0], speed=[10.0, 15.0])
    reversing, jumps = analysis.distance_drops(rows)
    assert (reversing[1], jumps[1]) == (not is_jump, is_jump)


def test_any_onset_combines_labels_without_double_counting():
    labels = {
        "off_road": [False, True, True, False],
        "near_stop": [False, True, True, True],
        "reversing": [False, False, False, True],
    }
    assert all_onsets(labels)["any"] == [1, 3]


def test_lead_up_split_excludes_trouble_and_uses_two_seconds():
    n = 30
    top1 = [0.9] * n
    for i in range(10, 20):
        top1[i] = 0.4
    on_road = [i != 20 for i in range(n)]
    labels, _ = trouble_labels(trace(n, on_road=on_road, top1=top1))
    result = lead_up([{"top1": p, "margin": p, "entropy": 1 - p} for p in top1], labels)
    before = result["off_road"]["lead_up"]
    assert result["off_road"]["onsets"] == 1
    assert before["decisions"] == 10
    assert before["top1_median"] == pytest.approx(0.4)
    assert before["entropy_median"] == pytest.approx(0.6)
    calm = result["calm"]
    assert calm["decisions"] == n - 10 - 1
    assert calm["top1_median"] == pytest.approx(0.9)
    assert result["near_stop"] == {
        "onsets": 0,
        "lead_up": {
            "decisions": 0,
            "top1_median": None,
            "margin_median": None,
            "entropy_median": None,
        },
    }


def test_threshold_table_counts_both_directions():
    top1 = [0.9] * 30
    top1[3] = 0.35  # 9 decisions before the onset at 12: inside the window
    top1[1] = 0.35  # 11 decisions before: outside the window
    top1[25] = 0.55  # no onset follows
    result = threshold_table(top1, [12, 20], [False] * 30)
    assert result["excluded_decisions"] == 0
    table = {row["threshold"]: row for row in result["rows"]}
    low = table[0.4]
    assert (low["below"], low["followed_by_onset"], low["onsets_preceded"]) == (2, 1, 1)
    assert low["followed_by_onset_share"] == pytest.approx(0.5)
    assert low["onsets_preceded_share"] == pytest.approx(0.5)
    assert table[0.3]["below"] == 0
    assert table[0.3]["followed_by_onset_share"] is None
    assert table[0.3]["onsets_preceded_share"] == 0
    assert table[0.6]["below"] == 3
    assert table[0.9]["below"] == 3
    empty = threshold_table(top1, [], [False] * 30)["rows"]
    assert [row["threshold"] for row in empty] == list(analysis.THRESHOLDS)


def test_threshold_window_includes_ten_decisions_but_not_eleven():
    for gap, expected in ((10, 1), (11, 0)):
        top1 = [0.9] * 20
        top1[15 - gap] = 0.2
        row = threshold_table(top1, [15], [False] * 20)["rows"][0]
        assert (row["followed_by_onset"], row["onsets_preceded"]) == (expected, expected)


def test_rescue_distance_drop_and_stop_do_not_create_trouble_onsets():
    n = 32
    action = ["rescue" if i == 10 else "straight" for i in range(n)]
    distance = [float(i) for i in range(n)]
    for i in range(12, 18):
        distance[i] = 3.0  # the rescue puts the kart back down the track
    distance[28] = distance[27] - 0.5  # genuine reversing after the window
    speed = [0.0 if 11 <= i < 18 else 10.0 for i in range(n)]
    on_road = [i != 14 for i in range(n)]
    labels, excluded = trouble_labels(
        trace(n, action=action, distance=distance, speed=speed, on_road=on_road)
    )
    assert labels["rescue_recovery"] == [10 <= i <= 25 for i in range(n)]
    assert onsets(labels["reversing"]) == [28]
    assert onsets(labels["near_stop"]) == []
    assert onsets(labels["off_road"]) == [14]
    # An 8 m fall at 0 m/s is more than the kart could drive: a distance jump.
    assert [i for i, jump in enumerate(labels["distance_jump"]) if jump] == [12]
    assert excluded == {"off_road": 0, "near_stop": 1, "reversing": 0}


def game_rescue_trace(n=40, *, jump_at=17, jump=25.0, drop=20.0, drop_at=21, action="straight"):
    """The pattern seen in hacienda seed 303 without any model press.

    The kart drives on the road, leaves it at 10, stops at 14 while the bird lifts it,
    its location jumps at jump_at, and at 21 it is dropped back on the road with a
    lower distance before driving on.
    """
    on_road = [not 10 <= i < 21 for i in range(n)]
    speed = [0.0 if 14 <= i < 21 else 10.0 for i in range(n)]
    distance, location, x, d = [], [], 0.0, 0.0
    for i in range(n):
        if i == jump_at:
            x += jump
        elif i == drop_at:
            d -= drop  # dropped back on the road, further down the track
        elif speed[i] >= 1:
            x, d = x + 2.0, d + 2.0
        distance.append(d)
        location.append([x, 0.0, 0.0])
    return trace(
        n, on_road=on_road, speed=speed, distance=distance, location=location, action=action
    )


def test_game_rescue_without_a_press_does_not_create_near_stop_or_reversing():
    rows = game_rescue_trace()
    assert all(row["action"] != "rescue" for row in rows)
    assert analysis.game_rescues(rows) == [(14, 17)]
    labels, excluded = trouble_labels(rows)
    # Window: the slow run from 14, through RESCUE_RECOVERY decisions after the jump.
    last = 17 + analysis.RESCUE_RECOVERY
    assert labels["rescue_recovery"] == [14 <= i <= last for i in range(len(rows))]
    assert onsets(labels["near_stop"]) == []
    assert onsets(labels["reversing"]) == []
    assert onsets(labels["off_road"]) == [10]  # off_road is kept
    # The 20 m drop on landing is a distance jump, not reversing.
    assert [i for i, jump in enumerate(labels["distance_jump"]) if jump] == [21]
    assert excluded == {"off_road": 0, "near_stop": 1, "reversing": 0}


def test_drivable_distance_fall_inside_a_game_rescue_window_is_removed():
    # On the road at 22 and 23, inside the window that ends at 32.
    labels, excluded = trouble_labels(game_rescue_trace(drop=1.0, drop_at=23))
    assert not any(labels["distance_jump"])
    assert onsets(labels["reversing"]) == []
    assert excluded["reversing"] == 1


def test_game_rescues_are_reported_separately_from_model_presses():
    report = analyze(game_rescue_trace())
    recovery = report["rescue_recovery"]
    assert recovery["model_presses"] == 0
    assert recovery["game_rescues"] == 1
    assert recovery["game_rescue_steps"] == [17]
    assert recovery["game_rescue_jump_metres"] == analysis.GAME_RESCUE_JUMP_METRES == 5.0
    assert recovery["decisions"] == 17 + analysis.RESCUE_RECOVERY - 14 + 1
    text = format_report(report)
    assert "0 model rescue presses; 1 game rescue (location jump > 5 m" in text
    json.dumps(report, allow_nan=False)


def test_slow_stop_without_a_location_jump_is_not_a_game_rescue():
    n = 40
    speed = [0.0 if 14 <= i < 21 else 10.0 for i in range(n)]
    location = [[float(min(i, 14) + max(0, i - 20)), 0.0, 0.0] for i in range(n)]
    rows = trace(n, speed=speed, location=location)
    assert analysis.game_rescues(rows) == []
    labels, excluded = trouble_labels(rows)
    assert not any(labels["rescue_recovery"])
    assert onsets(labels["near_stop"]) == [14]  # a genuine stop stays labelled
    assert excluded["near_stop"] == 0


@pytest.mark.parametrize(
    ("jump", "expected"),
    [(analysis.GAME_RESCUE_JUMP_METRES, []), (analysis.GAME_RESCUE_JUMP_METRES + 0.1, [(14, 17)])],
)
def test_game_rescue_needs_a_jump_above_the_threshold(jump, expected):
    assert analysis.game_rescues(game_rescue_trace(jump=jump)) == expected


def test_fast_location_jump_is_not_a_game_rescue():
    location = [[float(i) + (30.0 if i >= 5 else 0.0), 0.0, 0.0] for i in range(20)]
    assert analysis.game_rescues(trace(20, location=location)) == []


def test_jump_after_a_model_press_belongs_to_that_press():
    action = ["rescue" if i == 15 else "straight" for i in range(40)]
    rows = game_rescue_trace(action=action)
    assert analysis.game_rescues(rows) == []
    report = analyze(rows)
    assert (
        report["rescue_recovery"]["model_presses"],
        report["rescue_recovery"]["game_rescues"],
    ) == (1, 0)
    assert report["labels"]["reversing"]["onsets"] == 0


def test_model_press_after_a_game_rescue_jump_is_a_repeat_press():
    action = ["rescue" if i == 19 else "straight" for i in range(40)]
    rows = game_rescue_trace(action=action)
    assert analysis.game_rescues(rows) == [(14, 17)]
    assert rescue_check(rows)["repeat_press_in_recovery"] == 1


def test_trouble_that_began_before_a_rescue_is_kept():
    n = 25
    action = ["rescue" if i == 8 else "straight" for i in range(n)]
    speed = [0.0 if 3 <= i < 14 else 10.0 for i in range(n)]
    labels, excluded = trouble_labels(trace(n, action=action, speed=speed))
    assert onsets(labels["near_stop"]) == [3]
    assert labels["near_stop"][3:14] == [True] * 11
    assert excluded["near_stop"] == 0


def test_rescue_recovery_is_reported_as_an_unmeasured_assumption():
    action = ["rescue" if i == 2 else "straight" for i in range(10)]
    distance = [0.0, 1.0, 2.0, 1.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    report = analyze(trace(10, action=action, distance=distance))
    recovery = report["rescue_recovery"]
    assert (recovery["model_presses"], recovery["game_rescues"], recovery["decisions"]) == (1, 0, 8)
    assert recovery["window_seconds"] == analysis.RESCUE_RECOVERY_SECONDS == 3.0
    assert recovery["window_measured"] is False
    assert report["labels"]["reversing"]["onsets"] == 0
    assert report["labels"]["reversing"]["onsets_excluded_by_rescue_recovery"] == 1
    assert "removed by rescue" in format_report(report)


def test_threshold_counts_skip_decisions_in_trouble_or_recovery():
    top1 = [0.9] * 30
    top1[5] = 0.2  # clean, followed by the onset at 12
    top1[11] = 0.2  # already off-road
    top1[3] = 0.2  # inside a rescue recovery window
    excluded = [i in (3, 11) for i in range(30)]
    result = threshold_table(top1, [12], excluded)
    row = result["rows"][0]
    assert result["excluded_decisions"] == 2
    assert (row["below"], row["followed_by_onset"]) == (1, 1)
    assert row["onsets_preceded"] == 1


def test_base_rate_counts_every_eligible_decision_followed_by_an_onset():
    top1 = [0.9] * 30
    top1[5] = 0.35  # followed by the onset at 12
    top1[27] = 0.35  # no onset follows
    excluded = [i < 3 for i in range(30)]
    result = threshold_table(top1, [12, 25], excluded)
    # Eligible 3..29; 3..11 precede the onset at 12 and 15..24 the onset at 25.
    assert result["base_rate"] == {
        "decisions": 27,
        "followed_by_onset": 9 + 10,
        "followed_by_onset_share": pytest.approx(19 / 27),
    }
    # Excluded decisions are left out even when an onset follows them.
    assert threshold_table(top1, [12, 25], [False] * 30)["base_rate"]["decisions"] == 30
    assert threshold_table(top1, [12, 25], [False] * 30)["base_rate"]["followed_by_onset"] == 20


def test_lift_divides_each_row_share_by_the_base_rate_share():
    top1 = [0.9] * 30
    top1[5] = 0.35
    top1[27] = 0.35
    rows = {
        row["threshold"]: row
        for row in threshold_table(top1, [12, 25], [i < 3 for i in range(30)])["rows"]
    }
    assert rows[0.4]["followed_by_onset_share"] == pytest.approx(0.5)
    assert rows[0.4]["lift"] == pytest.approx(0.5 / (19 / 27))
    assert rows[0.3]["below"] == 0
    assert rows[0.3]["lift"] is None  # no decisions below the threshold
    # No onsets: the base rate is 0, so lift is undefined rather than 0 or infinite.
    no_onsets = threshold_table(top1, [], [False] * 30)
    assert no_onsets["base_rate"]["followed_by_onset_share"] == 0
    assert all(row["lift"] is None for row in no_onsets["rows"])
    # Every decision excluded: no base rate at all.
    none_eligible = threshold_table(top1, [12], [True] * 30)
    assert none_eligible["base_rate"]["followed_by_onset_share"] is None
    assert all(row["lift"] is None for row in none_eligible["rows"])


def test_report_stores_and_prints_base_rate_and_lift():
    n = 30
    action = ["rescue" if i == 0 else "straight" for i in range(n)]
    on_road = [not 20 <= i < 23 for i in range(n)]
    top1 = [0.25 if 16 <= i < 20 else 0.9 for i in range(n)]
    report = analyze(trace(n, action=action, on_road=on_road, top1=top1))
    # Eligible: 16..19 and 23..29; only 16..19 precede the onset at 20.
    assert report["thresholds"]["base_rate"] == {
        "decisions": 11,
        "followed_by_onset": 4,
        "followed_by_onset_share": pytest.approx(4 / 11),
    }
    row = report["thresholds"]["rows"][0]
    assert (row["below"], row["followed_by_onset"]) == (4, 4)
    assert row["lift"] == pytest.approx(11 / 4)
    text = format_report(report)
    assert "2.75" in text
    assert "4/11 (36%)" in text
    assert "base rate" in text
    json.dumps(report, allow_nan=False)


def test_printed_counts_use_singular_and_plural():
    one = format_report(analyze(trace(1, action="rescue")))
    assert "1 decision, " in one
    assert "1 model rescue press; 0 game rescues" in one
    assert "0 distance jumps" in one
    assert "1 decision in the assumed" in one
    assert "1 decision already in trouble or rescue recovery is left out" in one
    assert "0 repeat presses in recovery" in one
    many = format_report(analyze(trace(2, action="rescue")))
    assert "2 decisions, " in many
    assert "2 model rescue presses; 0 game rescues" in many
    assert "2 decisions in the assumed" in many
    assert "2 decisions already in trouble or rescue recovery are left out" in many
    assert "1 repeat press in recovery" in many


def test_report_excludes_troubled_and_recovering_decisions_from_threshold_counts():
    n = 30
    action = ["rescue" if i == 0 else "straight" for i in range(n)]
    on_road = [not 20 <= i < 23 for i in range(n)]
    report = analyze(trace(n, action=action, on_road=on_road, top1=0.25))
    assert report["thresholds"]["excluded_decisions"] == 16 + 3
    row = report["thresholds"]["rows"][0]
    assert row["below"] == n - 19
    assert (row["onsets"], row["onsets_preceded"]) == (1, 1)


def test_calm_group_excludes_rescue_recovery_decisions():
    n = 30
    action = ["rescue" if i == 0 else "straight" for i in range(n)]
    top1 = [0.3 if i <= 15 else 0.9 for i in range(n)]
    report = analyze(trace(n, action=action, top1=top1))
    calm = report["lead_up"]["calm"]
    assert calm["decisions"] == n - 16
    assert calm["top1_median"] == pytest.approx(0.9)


def test_repeat_rescue_presses_in_recovery_are_counted_not_binned():
    n = 30
    presses = (2, 5, 25)  # 5 is 3 decisions after 2; 25 is 20 after 5
    action = ["rescue" if i in presses else "straight" for i in range(n)]
    rescue = [0.6 if i in presses else 0.01 for i in range(n)]
    rows = trace(
        n, action=action, rescue=rescue, top1=[0.3 if i in presses else 0.9 for i in range(n)]
    )
    result = rescue_check(rows)
    assert result["repeat_press_in_recovery"] == 1
    bins = {(b["low"], b["high"]): b for b in result["bins"]}
    assert bins[(0.5, 1.0)]["decisions"] == 2
    assert sum(b["decisions"] for b in result["bins"]) == n - 1 - 1
    assert "1 repeat press in recovery" in format_report(analyze(rows))


def test_rescue_bins_use_the_state_measured_before_each_decision():
    rescue = [0.0, 0.05, 0.2, 0.4, 0.6, 1.0, 0.1, 0.3, 0.5]
    speed = [0.0] * 5 + [10.0] * 4
    on_road = [True, True, False, True, True, True, True, True, True]
    top1 = [(1 - r) / 2 for r in rescue]
    rows = trace(9, rescue=rescue, top1=top1, speed=speed, on_road=on_road)
    result = rescue_check(rows)
    assert result["excluded_first_decision"] == 1
    bins = {(b["low"], b["high"]): b for b in result["bins"]}
    # Decision 3 (0.4) follows off-road row 2; decision 5 (1.0) follows five slow rows.
    assert bins[(0.3, 0.5)]["decisions"] == 2
    assert bins[(0.3, 0.5)]["off_road"] == 1
    assert bins[(0.5, 1.0)]["decisions"] == 3
    assert bins[(0.5, 1.0)]["near_stop"] == 1
    assert bins[(0.5, 1.0)]["either_share"] == pytest.approx(1 / 3)
    assert bins[(0.0, 0.1)]["decisions"] == 1
    assert bins[(0.1, 0.3)]["decisions"] == 2
    assert sum(b["decisions"] for b in result["bins"]) == 8


def test_empty_trace_gives_a_complete_report():
    report = analyze([])
    assert report["decisions"] == 0
    assert all(entry["onsets"] == 0 for entry in report["labels"].values())
    assert report["lead_up"]["calm"]["top1_median"] is None
    assert all(row["below"] == 0 for row in report["thresholds"]["rows"])
    assert report["rescue"]["excluded_first_decision"] == 0
    assert report["rescue"]["repeat_press_in_recovery"] == 0
    json.dumps(report, allow_nan=False)
    assert "0 decisions" in format_report(report)


def test_trouble_free_and_single_decision_traces_do_not_divide_by_zero():
    for rows in (trace(40), trace(1)):
        report = analyze(rows)
        assert report["lead_up"]["any"]["onsets"] == 0
        assert report["lead_up"]["calm"]["decisions"] == len(rows)
        assert all(row["onsets_preceded_share"] is None for row in report["thresholds"]["rows"])
        json.dumps(report, allow_nan=False)
        format_report(report)


def test_rows_without_a_model_decision_are_skipped_and_reported():
    rows = trace(3) + [
        {"step": 3, "decision_made": False, "probabilities": None, "action": "finished"}
    ]
    report = analyze(rows)
    assert (report["decisions"], report["skipped_without_decision"]) == (3, 1)
    assert "Skipped 1 row without" in format_report(report)


def broken(change):
    rows = trace(3)
    change(rows[1])
    return rows


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (["not a row"], "not a JSON object"),
        (broken(lambda r: r.update(step=True)), "step"),
        (broken(lambda r: r.update(step=5)), "does not follow"),
        (broken(lambda r: r.update(tick=7)), "tick"),
        (broken(lambda r: r.update(action="nitro")), "unknown action"),
        (broken(lambda r: r.pop("probabilities")), "probabilities"),
        (broken(lambda r: r["probabilities"].pop("rescue")), "probabilities"),
        (broken(lambda r: r["probabilities"].update(straight=float("nan"))), "probabilities"),
        (broken(lambda r: r["probabilities"].update(straight=0.5)), "summing to one"),
        (broken(lambda r: r.update(evaluator=None)), "evaluator must"),
        (broken(lambda r: r["evaluator"].pop("speed")), "speed"),
        (broken(lambda r: r["evaluator"].update(distance=float("inf"))), "distance"),
        (broken(lambda r: r["evaluator"].update(on_road=1)), "on_road"),
        (broken(lambda r: r["evaluator"].pop("finished")), "finished"),
        (broken(lambda r: r["evaluator"].pop("location")), "location"),
        (broken(lambda r: r["evaluator"].update(location=[1.0, 2.0])), "location"),
        (broken(lambda r: r["evaluator"].update(location=[1.0, True, 0.0])), "location"),
        (broken(lambda r: r["evaluator"].update(location=[1.0, float("nan"), 0.0])), "location"),
        (broken(lambda r: r.update(decision_made="no")), "decision_made"),
    ],
)
def test_malformed_rows_fail_closed(rows, message):
    with pytest.raises(ValueError, match=message):
        validate_rows(rows)


def write_trace(directory, rows):
    directory.mkdir()
    (directory / "decisions.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def test_analyze_run_writes_once_and_refuses_to_overwrite(tmp_path):
    run = tmp_path / "run"
    write_trace(run, trace(12, on_road=[i < 11 for i in range(12)]))
    report = analyze_run(run)
    saved = json.loads((run / "analysis.json").read_text())
    assert saved == report
    assert saved["labels"]["off_road"]["onset_steps"] == [11]
    before = (run / "analysis.json").read_bytes()
    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        analyze_run(run)
    assert (run / "analysis.json").read_bytes() == before


def test_invalid_json_lines_are_rejected_with_their_line_number(tmp_path):
    run = tmp_path / "run"
    write_trace(run, trace(2))
    with (run / "decisions.jsonl").open("a") as file:
        file.write('{"step": NaN}\n')
    with pytest.raises(ValueError, match="line 3"):
        analyze_run(run)
    assert not (run / "analysis.json").exists()


def test_missing_trace_is_reported(tmp_path):
    with pytest.raises(FileNotFoundError, match="No decisions.jsonl"):
        analyze_run(tmp_path)


def test_plot_without_matplotlib_fails_before_writing(tmp_path, monkeypatch):
    run = tmp_path / "run"
    write_trace(run, trace(3))

    def missing():
        raise RuntimeError(analysis.INSTALL_HINT)

    monkeypatch.setattr(analysis, "load_pyplot", missing)
    with pytest.raises(RuntimeError, match=r"\.\[analysis\]"):
        analyze_run(run, tmp_path / "plot.png")
    assert not (run / "analysis.json").exists()


def test_missing_matplotlib_gives_an_install_hint(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def without_matplotlib(name, *args, **kwargs):
        if name.startswith("matplotlib"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_matplotlib)
    with pytest.raises(RuntimeError, match="pip install -e '.\\[analysis\\]'"):
        analysis.load_pyplot()


def test_existing_plot_is_not_overwritten(tmp_path):
    run = tmp_path / "run"
    write_trace(run, trace(3))
    (tmp_path / "plot.png").write_bytes(b"keep")
    with pytest.raises(FileExistsError, match="plot.png"):
        analyze_run(run, tmp_path / "plot.png")
    assert (tmp_path / "plot.png").read_bytes() == b"keep"
    assert not (run / "analysis.json").exists()
