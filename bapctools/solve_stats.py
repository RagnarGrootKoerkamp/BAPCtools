from collections.abc import Mapping
from multiprocessing import Pool
from pathlib import Path
from typing import Any, Final, Optional

from bapctools import bar, config, parallel
from bapctools.bar import ProgressBar
from bapctools.contest import call_api_get_json, get_contest_id

# Note on multiprocessing:
# Our custom parallel module uses light-weight threads, which all compete for the global interpreter lock:
# https://docs.python.org/3.10/glossary.html#term-global-interpreter-lock
# But matplotlib.pyplot almost exclusively uses the interpreter, so light-weight threads would simply
# wait on each other until they can obtain the lock.
# Instead, multiprocessing spawns full-fledged Python processes and pickles the arguments and return values.
# This means we cannot use closures or share global data, e.g. we cannot share `bar` instance between the processes.
# Our custom parallel module can be used for API fetching without problems.

BINS: Final[int] = 120
PENDING: Final[str] = "PENDING"
JUDGEMENT_COLORS: Final[Mapping[str, str]] = {
    "AC": "lime",
    "WA": "red",
    "TLE": "#c0f",
    "RTE": "orange",
    PENDING: "skyblue",
}


# Turns an endpoint list result into an object, mapped by 'id'
def get_json_assoc(url: str) -> dict[str, dict[str, Any]]:
    return {o["id"]: o for o in call_api_get_json(url)}


def time_string_to_minutes(time_string: Optional[str]) -> float:
    hours, minutes, seconds = (time_string or "0:0:0").split(":")
    return int(hours) * 60 + int(minutes) + float(seconds) / 60


def plot_problem(
    minutes: list[dict[str, int]],
    label: str,
    judgement_types: dict[str, dict[str, Any]],
) -> None:
    import matplotlib.pyplot as plt  # Have to import it separately in multiprocessing worker.

    fig, ax = plt.subplots(figsize=(12, 2))
    # Ugly accumulator. Matplotlib doesn't support negative stacked bars properly: https://stackoverflow.com/a/38900035
    neg_acc = [0] * BINS
    # Reverse order, so that the order at the bottom is WA-TLE-RTE
    for jt in sorted(judgement_types, reverse=True):
        if jt == "CE":
            continue
        is_neg = any(m[jt] < 0 for m in minutes)
        ax.bar(
            range(BINS),
            [m[jt] for m in minutes],
            1,
            color=JUDGEMENT_COLORS.get(jt) or JUDGEMENT_COLORS["RTE"],
            bottom=neg_acc if is_neg else None,
        )
        if is_neg:
            neg_acc = [a + b for a, b in zip(neg_acc, (m[jt] for m in minutes))]
    ax.axhline(y=0, linewidth=1, color="gray")
    ax.autoscale(enable=True, axis="both", tight=True)
    fig.subplots_adjust(left=0, right=1, bottom=0, top=1)
    ax.axis("off")
    fig.tight_layout(pad=0)
    fig.savefig(f"solve_stats/activity/{label}.pdf", bbox_inches="tight", transparent=True)


@bar.restore
def generate_solve_stats(post_freeze: bool) -> None:
    # Import takes more than 1000 ms to evaluate, so only import inside function (when it is actually needed)
    import matplotlib
    import matplotlib.pyplot as plt

    # Default back-end uses Qt, which cannot run in parallel threads
    # See: https://github.com/matplotlib/matplotlib/issues/13296
    matplotlib.use("pdf")

    num_jobs = max(1, config.args.jobs)

    contest_id = get_contest_id()
    url_prefix = f"/contests/{contest_id}/"

    local_bar = bar.use_globally(ProgressBar("Fetching", count=3, max_len=len("Contest data")))

    local_bar.start("Contest")
    contest = call_api_get_json(url_prefix)
    local_bar.done()

    freeze_duration = time_string_to_minutes(contest.get("scoreboard_freeze_duration"))
    contest_duration = time_string_to_minutes(contest.get("duration"))
    scale = contest_duration / BINS if contest_duration > 0 else 1

    def get_contest_data(i_endpoint: tuple[int, str]) -> None:
        i, endpoint = i_endpoint
        data[i] = get_json_assoc(url_prefix + endpoint)

    local_bar.start("Contest data")
    data: list[Optional[dict[str, Any]]] = [None] * 5
    parallel.run_tasks(
        get_contest_data,
        list(
            enumerate(["problems", "submissions", "teams?public=1", "languages", "judgement-types"])
        ),
    )
    problems, submissions, teams, languages, judgement_types = data
    assert problems is not None, "Could not fetch problems"
    assert submissions is not None, "Could not fetch submissions"
    assert teams is not None, "Could not fetch teams"
    assert languages is not None, "Could not fetch languages"
    assert judgement_types is not None, "Could not fetch judgement_types"
    local_bar.done()

    assert PENDING not in judgement_types
    judgement_types[PENDING] = {"id": PENDING, "name": "pending"}

    local_bar.start("Judgements")
    for j in call_api_get_json(f"{url_prefix}judgements"):
        # Firstly, only one judgement should be 'valid': in case of rejudgings, this should be the "active" judgement.
        # Secondly, note that the submissions list only contains submissions that were submitted on time,
        # while the judgements list contains all judgements, therefore the submission might not exist.
        if j["valid"] and j["submission_id"] in submissions:
            # Add judgement to submission.
            submissions[j["submission_id"]]["judgement"] = j
    local_bar.done()
    local_bar.finalize()

    class Submission:
        def __init__(self, data: Any) -> None:
            assert isinstance(data, dict)
            self.minute = time_string_to_minutes(data.get("contest_time"))
            self.time_slot = int(self.minute / scale)
            self.team = data["team_id"]
            self.problem = data["problem_id"]
            self.language = data["language_id"]
            if "judgement" in data:
                self.judgement_type = data["judgement"]["judgement_type_id"]
            else:
                self.judgement_type = None
            self.pending = not post_freeze and self.minute >= contest_duration - freeze_duration
            self.pending_judgement_type = PENDING if self.pending else self.judgement_type

    contest_submissions = []
    for data in submissions.values():
        s = Submission(data)
        if s.team not in teams:
            continue
        if s.judgement_type is None:
            continue
        if 0 <= s.minute < contest_duration:
            contest_submissions.append(s)

    def plot_activity() -> None:
        ac_teams: dict[str, set[str]] = {p: set() for p in problems}
        stats = {p: [dict.fromkeys(judgement_types, 0) for _ in range(BINS)] for p in problems}
        stats_sum = {p: dict.fromkeys(judgement_types, 0) for p in problems}
        for s in contest_submissions:
            if s.pending_judgement_type == "AC":
                ac_teams[s.problem].add(s.team)
            score = 1 if s.pending_judgement_type in ["AC", PENDING] else -1
            stats[s.problem][s.time_slot][s.pending_judgement_type] += score
            stats_sum[s.problem][s.pending_judgement_type] += 1

        Path("solve_stats/activity").mkdir(parents=True, exist_ok=True)
        with Pool(num_jobs) as p:
            p.starmap(
                plot_problem,
                [
                    # Passing all required data to plot_problem, because we can't use closures (see comment at top of file)
                    [stats[problem_id], problems[problem_id]["label"], judgement_types]
                    for problem_id in stats
                ],
            )

        macros = []
        for problem_id in sorted(stats):
            submitted = sum(stats_sum[problem_id].values())
            accepted = len(ac_teams[problem_id])
            pending = stats_sum[problem_id][PENDING]
            label = problems[problem_id]["label"]

            name = rf"\solvestats{label}"
            body = rf"\printsolvestats{{{submitted}}}{{{accepted}}}{{{pending}}}"
            macros.append(rf"\providecommand{{{name}}}{{{body}}}")

        Path("solve_stats/problem_stats.tex").write_text("\n".join(macros) + "\n")

    def plot_language_stats() -> None:
        language_stats = {lang: dict.fromkeys(judgement_types, 0) for lang in languages}
        for s in contest_submissions:
            language_stats[s.language][s.pending_judgement_type] += 1

        fig, ax = plt.subplots(figsize=(8, 4))
        for j, (judgement_type, color) in enumerate(JUDGEMENT_COLORS.items()):
            ax.bar(
                [i + (j - 2) * 0.15 for i in range(len(languages))],
                [language_stats[lang][judgement_type] for lang in languages],
                0.15,
                label=judgement_types[judgement_type]["name"],
                color=color,
            )
        ax.set_xticks(range(len(languages)), [lang["name"] for lang in languages.values()])
        ax.legend()
        fig.tight_layout()
        fig.savefig("solve_stats/language_stats.pdf", bbox_inches="tight", transparent=True)

    def plot_active_teams() -> None:
        team_ac_time: dict[str, dict[str, int]] = {t: {} for t in teams}
        team_submit_time: dict[str, set[int]] = {t: set() for t in teams}
        for s in contest_submissions:
            team_submit_time[s.team].add(s.time_slot)
            if s.judgement_type != "AC":
                continue
            # we only consider the first AC for each problem
            team_ac_time[s.team].setdefault(s.problem, s.time_slot)
            if s.time_slot < team_ac_time[s.team][s.problem]:
                team_ac_time[s.team][s.problem] = s.time_slot

        fig, ax = plt.subplots(figsize=(8, 4))

        def add_plot(data: list[int], label: str, color: str) -> None:
            ax.barh(
                [i + 0.5 for i in range(len(data))],
                [(i + 1) * scale for i in sorted(data, reverse=True)],
                1,
                label=label,
                color=color,
            )

        last_submit = [max(times, default=-1) for times in team_submit_time.values()]
        add_plot(last_submit, "Teams Submitting", JUDGEMENT_COLORS["WA"])

        last_ac = [max(times.values(), default=-1) for times in team_ac_time.values()]
        add_plot(last_ac, "Teams AC", JUDGEMENT_COLORS["AC"])

        ax.autoscale(enable=True, axis="both", tight=True)
        plt.xticks(range(0, int(contest_duration) + 1, 60))
        fig.savefig("solve_stats/active_teams.pdf", bbox_inches="tight", transparent=True)

    plots = {
        "Problem activity": plot_activity,
        "Language stats": plot_language_stats,
        "Active Teams": plot_active_teams,
    }

    Path("solve_stats").mkdir(parents=True, exist_ok=True)

    local_bar = bar.use_globally(ProgressBar("Plotting", items=list(plots)))
    for name, function in plots.items():
        local_bar.start(name)
        function()
        local_bar.done()
    local_bar.finalize()
