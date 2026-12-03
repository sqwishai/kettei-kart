"""Relate recorded probabilities to later trouble; reads a trace and makes no API calls.

Trouble labels come only from the evaluator field, which never enters model inputs.
The model's own choices, including rescue, never define a label. Every result is a
descriptive correlation within one recorded run.
"""

import json
import math
import statistics
from itertools import count, groupby
from pathlib import Path

from .actions import ACTION_SECONDS, ACTION_TICKS, OUTCOMES
from .client import validate_probabilities

LABELS = ("off_road", "near_stop", "reversing")
WINDOW_SECONDS = 2.0
WINDOW = round(WINDOW_SECONDS / ACTION_SECONDS)
# The shortest near-stop span that metrics.driving_metrics counts as prolonged.
NEAR_STOP_DECISIONS = next(n for n in count(1) if n * ACTION_SECONDS >= 1)
# Neither the trace, the evaluator nor the engine binding reports how long a rescue
# animation lasts. This window is a fixed assumption, not a measured duration.
RESCUE_RECOVERY_SECONDS = 3.0
RESCUE_RECOVERY = round(RESCUE_RECOVERY_SECONDS / ACTION_SECONDS)
# Rescue moves the kart; its effects are not driving trouble for these labels.
RESCUE_SENSITIVE = ("near_stop", "reversing")
# The game also rescues a stuck kart without a press: the kart stops, the rescue bird
# lifts it and its location jumps. No driving covers this distance in one decision
# below 1 m/s, so a larger jump while slow is read as a game rescue.
GAME_RESCUE_JUMP_METRES = 5.0
# Overall distance is measured along the track, so on curves it can change somewhat
# faster than the kart moves. In the recorded runs, drops seen during continuous
# driving exceed the speed allowance by at most 2.0 m; the smallest drop clearly not
# from driving (a kart set back on the road) exceeds it by 2.4 m. A larger drop is
# a distance jump, not reversing.
DISTANCE_JUMP_MARGIN_METRES = 2.2
THRESHOLDS = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
RESCUE_BINS = ((0.0, 0.1), (0.1, 0.3), (0.3, 0.5), (0.5, 1.0))
SPAN_STYLE = {
    "off_road": ("#257de0", "//"),
    "near_stop": ("#f47230", "\\\\"),
    "reversing": ("#00b894", ".."),
}
INSTALL_HINT = "Plotting needs matplotlib: python -m pip install -e '.[analysis]'"


def _finite(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def validate_rows(rows: list) -> tuple[list[dict], int]:
    """Return the rows holding a model decision and the number of rows skipped.

    Rows marked ``decision_made: false`` carry no probabilities and are skipped.
    Every other row must be complete and consecutive; anything else is rejected.
    """
    decided, skipped = [], 0
    for number, row in enumerate(rows, 1):
        where = f"Trace row {number}"
        if not isinstance(row, dict):
            raise ValueError(f"{where} is not a JSON object")
        made = row.get("decision_made", True)
        if not isinstance(made, bool):
            raise ValueError(f"{where}: decision_made must be true or false")
        if not made:
            skipped += 1
            continue
        step, tick = row.get("step"), row.get("tick")
        if not isinstance(step, int) or isinstance(step, bool) or step < 0:
            raise ValueError(f"{where}: step must be a non-negative integer")
        if decided and step != decided[-1]["step"] + 1:
            raise ValueError(f"{where}: step {step} does not follow step {decided[-1]['step']}")
        if not isinstance(tick, int) or isinstance(tick, bool) or tick != (step + 1) * ACTION_TICKS:
            raise ValueError(f"{where}: tick must equal (step + 1) * {ACTION_TICKS}")
        if row.get("action") not in OUTCOMES:
            raise ValueError(f"{where}: unknown action {row.get('action')!r}")
        try:
            validate_probabilities(row.get("probabilities"))
        except ValueError:
            raise ValueError(
                f"{where}: probabilities must give each of the {len(OUTCOMES)} controls "
                "a finite value in [0, 1], summing to one"
            ) from None
        evaluator = row.get("evaluator")
        if not isinstance(evaluator, dict):
            raise ValueError(f"{where}: evaluator must be a JSON object")
        for key in ("distance", "speed"):
            if not _finite(evaluator.get(key)):
                raise ValueError(f"{where}: evaluator {key} must be a finite number")
        for key in ("on_road", "finished"):
            if not isinstance(evaluator.get(key), bool):
                raise ValueError(f"{where}: evaluator {key} must be true or false")
        location = evaluator.get("location")
        if not isinstance(location, list) or len(location) != 3 or not all(map(_finite, location)):
            raise ValueError(f"{where}: evaluator location must be three finite numbers")
        decided.append(row)
    return decided, skipped


def confidence(probabilities: dict[str, float]) -> dict[str, float]:
    """Top-1, top-1 minus top-2, and entropy over the nine controls scaled to 0..1.

    Entropy uses the distribution rescaled to sum to exactly one, so recorded
    rounding cannot push it outside 0..1. Top-1 and margin use recorded values.
    """
    ordered = sorted(probabilities.values(), reverse=True)
    total = sum(ordered)
    entropy = -sum(p / total * math.log(p / total) for p in ordered if p > 0)
    return {
        "top1": ordered[0],
        "margin": ordered[0] - ordered[1],
        "entropy": min(1.0, max(0.0, entropy / math.log(len(OUTCOMES)))),
    }


def spans(flags: list[bool]) -> list[tuple[int, int]]:
    """Half-open index ranges of each contiguous run of true values."""
    result, start = [], 0
    for value, group in groupby(flags):
        length = sum(1 for _ in group)
        if value:
            result.append((start, start + length))
        start += length
    return result


def onsets(flags: list[bool]) -> list[int]:
    """The first index of each contiguous trouble span."""
    return [start for start, _ in spans(flags)]


def model_presses(rows: list[dict]) -> list[int]:
    """Indices of decisions where the model chose rescue."""
    return [i for i, row in enumerate(rows) if row["action"] == "rescue"]


def _slow(row: dict) -> bool:
    return abs(row["evaluator"]["speed"]) < 1


def game_rescues(rows: list[dict]) -> list[tuple[int, int]]:
    """(window start, jump) for each rescue the game made without a model press.

    A jump is a location change above GAME_RESCUE_JUMP_METRES between consecutive
    decisions that both measured below 1 m/s, with no model press in the
    RESCUE_RECOVERY decisions up to and including it. The window starts at the first
    decision of the contiguous below-1 m/s run holding the jump. Evaluator data only.
    """
    presses = model_presses(rows)
    result = []
    for i in range(1, len(rows)):
        jump = math.dist(rows[i - 1]["evaluator"]["location"], rows[i]["evaluator"]["location"])
        if (
            jump > GAME_RESCUE_JUMP_METRES
            and _slow(rows[i - 1])
            and _slow(rows[i])
            and not any(0 <= i - press <= RESCUE_RECOVERY for press in presses)
        ):
            start = i
            while start > 0 and _slow(rows[start - 1]):
                start -= 1
            result.append((start, i))
    return result


def recovery_windows(rows: list[dict]) -> list[tuple[int, int]]:
    """Inclusive (first, last) decisions of every rescue recovery window.

    A model press covers itself and the RESCUE_RECOVERY decisions (3 game seconds)
    after it; a game rescue covers its slow run up to the jump and the same span
    after the jump.
    """
    windows = [(press, press + RESCUE_RECOVERY) for press in model_presses(rows)]
    windows += [(start, jump + RESCUE_RECOVERY) for start, jump in game_rescues(rows)]
    return windows


def rescue_recovery(rows: list[dict]) -> list[bool]:
    """Mark every decision inside a model press's or a game rescue's recovery window.

    This window only removes labels; a rescue never creates trouble.
    """
    windows = recovery_windows(rows)
    return [any(first <= i <= last for first, last in windows) for i in range(len(rows))]


def distance_drops(rows: list[dict]) -> tuple[list[bool], list[bool]]:
    """Split each fall in overall distance into reversing, a distance jump or neither.

    A fall since the previous decision larger than the larger of the two measured
    speeds times ACTION_SECONDS plus DISTANCE_JUMP_MARGIN_METRES is more than the
    kart could have driven: a distance jump, on or off the road. A smaller fall is
    reversing only when the kart was on the road at both decisions; off the road,
    distance measured along the track jumps in both directions, and off_road
    already covers that time. The first decision has no previous distance.
    """
    reversing, jumps = [False] * len(rows), [False] * len(rows)
    for i in range(1, len(rows)):
        before, after = rows[i - 1]["evaluator"], rows[i]["evaluator"]
        drop = before["distance"] - after["distance"]
        if drop > 0:
            speed = max(abs(before["speed"]), abs(after["speed"]))
            drivable = speed * ACTION_SECONDS + DISTANCE_JUMP_MARGIN_METRES
            if drop > drivable:
                jumps[i] = True
            elif before["on_road"] and after["on_road"]:
                reversing[i] = True
    return reversing, jumps


def trouble_labels(rows: list[dict]) -> tuple[dict[str, list[bool]], dict[str, int]]:
    """Label each decision from the evaluator measurement taken after its control.

    near_stop uses the rule in metrics.driving_metrics: a contiguous run below
    1 m/s lasting at least one game second. reversing means overall distance fell
    since the previous decision by no more than the kart could drive, with the kart
    on the road at both decisions (see distance_drops); larger falls are marked
    distance_jump, which is not trouble.
    A near_stop or reversing span whose onset lies inside rescue_recovery is
    attributed to the rescue and removed whole; off_road is kept. Returns the
    labels, including rescue_recovery and distance_jump, and the number of onsets
    removed per label.
    """
    evaluators = [row["evaluator"] for row in rows]
    near_stop = [False] * len(rows)
    for start, end in spans([abs(e["speed"]) < 1 for e in evaluators]):
        if (end - start) * ACTION_SECONDS >= 1:
            near_stop[start:end] = [True] * (end - start)
    recovery = rescue_recovery(rows)
    reversing, jumps = distance_drops(rows)
    labels = {
        "off_road": [not e["on_road"] for e in evaluators],
        "near_stop": near_stop,
        "reversing": reversing,
        "rescue_recovery": recovery,
        "distance_jump": jumps,
    }
    excluded = dict.fromkeys(LABELS, 0)
    for name in RESCUE_SENSITIVE:
        for start, end in spans(labels[name]):
            if recovery[start]:
                labels[name][start:end] = [False] * (end - start)
                excluded[name] += 1
    return labels, excluded


def all_onsets(labels: dict[str, list[bool]]) -> dict[str, list[int]]:
    """Onsets per label, plus "any": every index where at least one label begins."""
    result = {name: onsets(labels[name]) for name in LABELS}
    result["any"] = sorted({i for name in LABELS for i in result[name]})
    return result


def lead_up_indices(onset_indices: list[int]) -> set[int]:
    """Decisions in the WINDOW rows (2 game seconds) before each onset."""
    return {i for j in onset_indices for i in range(max(0, j - WINDOW), j)}


def summarize(values: list[dict[str, float]]) -> dict:
    """Count and median confidence; medians are null for an empty group."""
    result = {"decisions": len(values)}
    for key in ("top1", "margin", "entropy"):
        result[f"{key}_median"] = statistics.median(v[key] for v in values) if values else None
    return result


def lead_up(confidences: list[dict], labels: dict[str, list[bool]]) -> dict:
    """Compare confidence before onsets with calm decisions.

    Lead-up decisions carry no trouble label themselves. Calm decisions carry no
    trouble label, are outside every rescue_recovery window and fall outside every
    lead-up window of every label.
    """
    troubled = [any(labels[name][i] for name in LABELS) for i in range(len(confidences))]
    recovering = labels["rescue_recovery"]
    starts = all_onsets(labels)
    windows = {name: lead_up_indices(indices) for name, indices in starts.items()}
    calm = [
        c
        for i, c in enumerate(confidences)
        if not troubled[i] and not recovering[i] and i not in windows["any"]
    ]
    result = {"calm": summarize(calm)}
    for name in (*LABELS, "any"):
        before = [confidences[i] for i in sorted(windows[name]) if not troubled[i]]
        result[name] = {"onsets": len(starts[name]), "lead_up": summarize(before)}
    return result


def share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def lift(part: float | None, base: float | None) -> float | None:
    """A share divided by the base-rate share; null when either is missing or base is 0."""
    return part / base if part is not None and base else None


def threshold_table(top1: list[float], onset_indices: list[int], excluded: list[bool]) -> dict:
    """For each threshold, relate below-threshold decisions to onsets within 2 seconds.

    A decision i and an onset j are paired when j - WINDOW <= i < j, in both
    directions. Windows at the start and end of a trace are truncated. Excluded
    decisions (already in trouble or rescue recovery) are left out of "below",
    "followed_by_onset" and the base rate; "onsets_preceded" still looks at every
    decision. The base rate is the share of all eligible decisions followed by an
    onset; each row's lift is its "followed_by_onset" share divided by that share.
    """
    onset_set = set(onset_indices)

    def followed_count(indices: list[int]) -> int:
        return sum(any(j in onset_set for j in range(i + 1, i + WINDOW + 1)) for i in indices)

    eligible = [i for i in range(len(top1)) if not excluded[i]]
    base_followed = followed_count(eligible)
    base_share = share(base_followed, len(eligible))
    table = []
    for threshold in THRESHOLDS:
        below = [i for i in eligible if top1[i] < threshold]
        followed = followed_count(below)
        followed_share = share(followed, len(below))
        preceded = sum(
            any(top1[i] < threshold for i in range(max(0, j - WINDOW), j)) for j in onset_indices
        )
        table.append(
            {
                "threshold": threshold,
                "below": len(below),
                "followed_by_onset": followed,
                "followed_by_onset_share": followed_share,
                "lift": lift(followed_share, base_share),
                "onsets": len(onset_indices),
                "onsets_preceded": preceded,
                "onsets_preceded_share": share(preceded, len(onset_indices)),
            }
        )
    return {
        "excluded_decisions": sum(excluded),
        "base_rate": {
            "decisions": len(eligible),
            "followed_by_onset": base_followed,
            "followed_by_onset_share": base_share,
        },
        "rows": table,
    }


def rescue_check(rows: list[dict]) -> dict:
    """Bin the rescue probability; describe the kart as measured before each decision.

    The state is the previous row's evaluator, so a rescue press cannot affect
    its own label. Near-stopped means the previous NEAR_STOP_DECISIONS speeds
    (one game second) were all below 1 m/s, looking back only. The first
    decision has no earlier measurement in the trace and is excluded. A rescue
    press inside an earlier press's recovery window, or after the jump of a game
    rescue within its window, measures that rescue, not the driving before it: it is
    counted as a repeat press and not binned.
    """
    presses = model_presses(rows)
    after_game = [(jump, jump + RESCUE_RECOVERY) for _, jump in game_rescues(rows)]
    repeats = 0
    bins = [
        {"low": low, "high": high, "decisions": 0, "near_stop": 0, "off_road": 0, "either": 0}
        for low, high in RESCUE_BINS
    ]
    for i in range(1, len(rows)):
        if rows[i]["action"] == "rescue" and (
            any(0 < i - press <= RESCUE_RECOVERY for press in presses)
            or any(jump < i <= last for jump, last in after_game)
        ):
            repeats += 1
            continue
        p = rows[i]["probabilities"]["rescue"]
        entry = next(b for b in bins if p < b["high"] or b["high"] == RESCUE_BINS[-1][1])
        stopped = i >= NEAR_STOP_DECISIONS and all(
            abs(rows[k]["evaluator"]["speed"]) < 1 for k in range(i - NEAR_STOP_DECISIONS, i)
        )
        off = not rows[i - 1]["evaluator"]["on_road"]
        entry["decisions"] += 1
        entry["near_stop"] += stopped
        entry["off_road"] += off
        entry["either"] += stopped or off
    for entry in bins:
        for key in ("near_stop", "off_road", "either"):
            entry[f"{key}_share"] = share(entry[key], entry["decisions"])
    return {
        "excluded_first_decision": min(1, len(rows)),
        "repeat_press_in_recovery": repeats,
        "bins": bins,
    }


def analyze(rows: list) -> dict:
    """Build the complete report from parsed trace rows."""
    decided, skipped = validate_rows(rows)
    confidences = [confidence(row["probabilities"]) for row in decided]
    labels, removed = trouble_labels(decided)
    starts = all_onsets(labels)
    steps = [row["step"] for row in decided]
    automatic = game_rescues(decided)
    excluded = [
        any(labels[name][i] for name in (*LABELS, "rescue_recovery")) for i in range(len(decided))
    ]
    return {
        "decisions": len(decided),
        "skipped_without_decision": skipped,
        "game_seconds": len(decided) * ACTION_SECONDS,
        "window_seconds": WINDOW_SECONDS,
        "labels": {
            name: {
                "decisions": sum(labels[name]),
                "seconds": sum(labels[name]) * ACTION_SECONDS,
                "onsets": len(starts[name]),
                "onset_steps": [steps[i] for i in starts[name]],
                "onsets_excluded_by_rescue_recovery": removed[name],
            }
            for name in LABELS
        },
        "rescue_recovery": {
            "model_presses": len(model_presses(decided)),
            "game_rescues": len(automatic),
            "game_rescue_steps": [steps[jump] for _, jump in automatic],
            "game_rescue_jump_metres": GAME_RESCUE_JUMP_METRES,
            "decisions": sum(labels["rescue_recovery"]),
            "window_seconds": RESCUE_RECOVERY_SECONDS,
            "window_measured": False,
            "note": (
                "Each model rescue press and the following 3 game seconds form a recovery "
                "window. A game rescue is a location jump above 5 m between consecutive "
                "decisions below 1 m/s with no model press in the previous 3 game seconds; "
                "its window runs from the start of that slow run to 3 game seconds after "
                "the jump. 3 seconds is a fixed assumption; the trace records no animation "
                "length. "
                "near_stop and reversing spans that begin inside it are removed; off_road "
                "is kept. Threshold counts (a) and (b) and the calm group exclude these "
                "decisions. Repeat rescue presses inside a window are not binned."
            ),
        },
        "distance_jumps": {
            "count": sum(labels["distance_jump"]),
            "steps": [steps[i] for i, jump in enumerate(labels["distance_jump"]) if jump],
            "in_rescue_recovery": sum(
                jump and recovering
                for jump, recovering in zip(
                    labels["distance_jump"], labels["rescue_recovery"], strict=True
                )
            ),
            "margin_metres": DISTANCE_JUMP_MARGIN_METRES,
            "note": (
                "Overall distance fell by more than the larger adjacent measured speed "
                "times 0.2 s plus the margin: more than the kart could drive. These are "
                "measurement jumps, not reversing, and are not trouble labels. A smaller "
                "fall counts as reversing only when the kart was on the road at both "
                "decisions: off the road, distance measured along the track jumps in both "
                "directions, and off_road already covers that time."
            ),
        },
        "lead_up": lead_up(confidences, labels),
        "thresholds": threshold_table([c["top1"] for c in confidences], starts["any"], excluded),
        "rescue": rescue_check(decided),
        "limits": (
            "One run is a small descriptive sample. These are correlations, not causes. "
            "Labels use evaluator measurements only; they never enter model inputs."
        ),
    }


def _value(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _count(n: int, singular: str, plural: str | None = None) -> str:
    return f"{n} {singular if n == 1 else plural or singular + 's'}"


def _percent(part: int, whole: int) -> str:
    return f"{part}/{whole}" + (f" ({100 * part / whole:.0f}%)" if whole else "")


def format_report(report: dict) -> str:
    """A compact terminal table of the report."""
    lines = [
        f"{_count(report['decisions'], 'decision')}, {report['game_seconds']:.1f} game seconds",
    ]
    if report["skipped_without_decision"]:
        lines.append(
            f"Skipped {_count(report['skipped_without_decision'], 'row')} without a model decision"
            " (decision_made: false)"
        )
    lines += ["", "Trouble (evaluator only)  decisions  seconds  onsets  removed by rescue"]
    for name, entry in report["labels"].items():
        lines.append(
            f"  {name:<23}{entry['decisions']:>10}{entry['seconds']:>9.1f}{entry['onsets']:>8}"
            f"{entry['onsets_excluded_by_rescue_recovery']:>18}"
        )
    recovery = report["rescue_recovery"]
    lines += [
        f"  {_count(recovery['model_presses'], 'model rescue press', 'model rescue presses')}; "
        f"{_count(recovery['game_rescues'], 'game rescue')} (location jump > "
        f"{recovery['game_rescue_jump_metres']:.0f} m below 1 m/s, no press)",
        f"  {_count(recovery['decisions'], 'decision')} in the assumed "
        f"{recovery['window_seconds']:.0f} s recovery windows (not measured)",
    ]
    jumps = report["distance_jumps"]
    lines.append(
        f"  {_count(jumps['count'], 'distance jump')} (distance fell more than speed x 0.2 s"
        f" + {jumps['margin_metres']:.1f} m; not reversing), {jumps['in_rescue_recovery']}"
        " in rescue recovery"
    )
    window = report["window_seconds"]
    lines += ["", f"Medians: {window:.0f} s before onsets vs calm  n  top-1  margin  entropy"]
    groups = [("calm", report["lead_up"]["calm"])] + [
        (f"before {name}", entry["lead_up"])
        for name, entry in report["lead_up"].items()
        if name != "calm"
    ]
    for name, entry in groups:
        lines.append(
            f"  {name:<36}{entry['decisions']:>5}{_value(entry['top1_median']):>7}"
            f"{_value(entry['margin_median']):>8}{_value(entry['entropy_median']):>9}"
        )
    lines += [
        "",
        f"Top-1 below  decisions  followed by an onset <= {window:.0f} s  lift  onsets with one before",
    ]
    thresholds = report["thresholds"]
    for row in thresholds["rows"]:
        lines.append(
            f"  {row['threshold']:<11.1f}{row['below']:>9}  "
            f"{_percent(row['followed_by_onset'], row['below']):<27}{_value(row['lift']):>6}  "
            f"{_percent(row['onsets_preceded'], row['onsets'])}"
        )
    base = thresholds["base_rate"]
    lines.append(
        f"  {'all':<11}{base['decisions']:>9}  "
        f"{_percent(base['followed_by_onset'], base['decisions']):<27}{'':>6}  "
        "base rate: every eligible decision"
    )
    excluded = thresholds["excluded_decisions"]
    lines += [
        f"  ({_count(excluded, 'decision')} already in trouble or rescue recovery "
        f"{'is' if excluded == 1 else 'are'} left out of the first two columns and the base rate)",
        "  (lift is a row's followed-by-onset share divided by the base-rate share)",
    ]
    lines += ["", "Rescue probability  decisions  near-stopped    off-road        either"]
    for entry in report["rescue"]["bins"]:
        n = entry["decisions"]
        lines.append(
            f"  {entry['low']:.1f}-{entry['high']:.1f}{n:>21}  "
            f"{_percent(entry['near_stop'], n):<16}{_percent(entry['off_road'], n):<16}"
            f"{_percent(entry['either'], n)}"
        )
    lines += [
        "  (state measured before each decision; the first decision and "
        f"{_count(report['rescue']['repeat_press_in_recovery'], 'repeat press', 'repeat presses')}"
        " in recovery are excluded)",
        "",
        report["limits"],
    ]
    return "\n".join(lines)


def read_trace(path: Path) -> list:
    """Parse decisions.jsonl strictly; NaN, Infinity and blank lines are rejected."""

    def reject(constant: str) -> None:
        raise ValueError(f"non-finite value {constant}")

    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            rows.append(json.loads(line, parse_constant=reject))
        except ValueError as error:
            raise ValueError(f"{path} line {number} is not valid JSON: {error}") from None
    return rows


def load_pyplot():
    try:
        import matplotlib
    except ImportError:
        raise RuntimeError(INSTALL_HINT) from None
    matplotlib.use("Agg")
    import matplotlib.pyplot as pyplot

    return pyplot


def plot_confidence(rows: list, output: Path, pyplot) -> None:
    """Top-1 probability at each decision time, with evaluator trouble shaded."""
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    decided, _ = validate_rows(rows)
    labels, _ = trouble_labels(decided)
    times = [row["step"] * ACTION_SECONDS for row in decided]
    figure, axis = pyplot.subplots(figsize=(12, 4), constrained_layout=True)
    for name in LABELS:
        color, hatch = SPAN_STYLE[name]
        for start, end in spans(labels[name]):
            # A row's measurement follows its control interval: shade that interval.
            axis.axvspan(
                times[start],
                times[end - 1] + ACTION_SECONDS,
                facecolor=color,
                edgecolor=color,
                alpha=0.22,
                hatch=hatch,
                linewidth=0,
            )
    axis.plot(times, [confidence(row["probabilities"])["top1"] for row in decided], "#222222", lw=1)
    axis.set(
        xlabel="Game seconds",
        ylabel="Top-1 probability",
        ylim=(0, 1.02),
        xlim=(0, max(times[-1] + ACTION_SECONDS if times else 0, ACTION_SECONDS)),
        title="Top-1 probability with evaluator-measured trouble",
    )
    axis.grid(axis="y", color="#dddddd", linewidth=0.6)
    axis.spines[["top", "right"]].set_visible(False)
    handles = [Line2D([], [], color="#222222", lw=1, label="Top-1 probability")] + [
        Patch(
            facecolor=SPAN_STYLE[name][0],
            edgecolor=SPAN_STYLE[name][0],
            alpha=0.22,
            hatch=SPAN_STYLE[name][1],
            label=name.replace("_", " "),
        )
        for name in LABELS
    ]
    axis.legend(
        handles=handles, loc="upper center", bbox_to_anchor=(0.5, -0.18), ncols=4, frameon=False
    )
    if not decided:
        axis.text(0.5, 0.5, "No decisions recorded", ha="center", transform=axis.transAxes)
    output.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(output, dpi=150)
    pyplot.close(figure)


def analyze_run(directory: Path, plot: Path | None = None) -> dict:
    """Write analysis.json (and optionally a plot) for one recorded run; never overwrite."""
    trace = directory / "decisions.jsonl"
    output = directory / "analysis.json"
    if not trace.is_file():
        raise FileNotFoundError(f"No decisions.jsonl in {directory}")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}")
    if plot is not None and plot.exists():
        raise FileExistsError(f"Refusing to overwrite {plot}")
    pyplot = load_pyplot() if plot is not None else None
    rows = read_trace(trace)
    report = analyze(rows)
    if plot is not None:
        plot_confidence(rows, plot, pyplot)
    with output.open("x", encoding="utf-8") as file:
        file.write(json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report
