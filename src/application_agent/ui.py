"""Local web UI: search for jobs, browse the results, write cover letters.

Start with `uv run application-ui`. It has no login and shows personal data, so it only listens
on 127.0.0.1 - don't expose the port. Job ads are untrusted: their text is only shown via
ui.label (escaped, never as HTML) and links are only opened if they are http(s).
"""

import asyncio
import logging
from collections.abc import Callable

from nicegui import ui

from application_agent.commute import BICYCLE_WARNING
from application_agent.config import UI_PORT
from application_agent.costs import track_costs
from application_agent.documents import save_cover_letter
from application_agent.export import export_excel
from application_agent.letters import write_cover_letter
from application_agent.models import JobStatus, SearchPreferences, TravelMode
from application_agent.preferences import ensure_home_coordinates, load_preferences
from application_agent.profile import get_profile
from application_agent.search import run_job_search
from application_agent.storage import StoredJob, load_jobs, set_status

logger = logging.getLogger(__name__)

ACTIVE, ALL = "active", "all"
# Rejected and dismissed postings are done with, so the default view hides them.
_FINISHED = {JobStatus.REJECTED, JobStatus.DISMISSED}
_STATUS_FILTERS = {ACTIVE: "Active", ALL: "All", **{status.value: status.value.capitalize() for status in JobStatus}}
_STATUS_COLORS = {
    JobStatus.NEW: "primary",
    JobStatus.APPLIED: "purple",
    JobStatus.INTERVIEW: "positive",
    JobStatus.REJECTED: "negative",
    JobStatus.DISMISSED: "grey",
}
_SORTS = {"score": "Best score", "newest": "Newest", "commute": "Shortest commute"}
_BUSY_MESSAGE = "Another search or cover letter is still running - please wait until it is finished."

# Searches and letters cost money: at most one at a time, also across several browser tabs.
_work_lock = asyncio.Lock()


def filter_jobs(jobs: list[StoredJob], query: str, status: str) -> list[StoredJob]:
    """Postings with the given status filter whose title, company or location contain ``query``."""
    needle = query.strip().lower()

    def matches(stored: StoredJob) -> bool:
        if status == ACTIVE and stored.status in _FINISHED:
            return False
        if status not in (ACTIVE, ALL) and stored.status != status:
            return False
        job = stored.scored.job
        return needle in f"{job.title} {job.company} {job.location}".lower()

    return [stored for stored in jobs if matches(stored)]


def sort_jobs(jobs: list[StoredJob], sort: str) -> list[StoredJob]:
    if sort == "newest":
        return sorted(jobs, key=lambda stored: stored.found_at, reverse=True)
    if sort == "commute":

        def minutes(stored: StoredJob) -> float:
            fastest = stored.scored.fastest_commute
            return fastest[1] if fastest else float("inf")  # unknown commutes last

        return sorted(jobs, key=minutes)
    return sorted(jobs, key=lambda stored: stored.scored.match.score, reverse=True)


def safe_url(url: str) -> str:
    """The url if it is a normal web link, otherwise "" - job ads must not smuggle in javascript: links."""
    return url if url.lower().startswith(("http://", "https://")) else ""


def _score_color(score: int) -> str:
    return "positive" if score >= 75 else "warning" if score >= 50 else "negative"


def _is_over_limit(stored: StoredJob, preferences: SearchPreferences | None) -> bool:
    fastest = stored.scored.fastest_commute
    return preferences is not None and fastest is not None and fastest[1] > preferences.max_commute_minutes


def _show_error(action: str, exc: Exception) -> None:
    logger.exception("%s failed", action)
    ui.notify(f"{action} failed: {exc}", type="negative", multi_line=True, close_button=True, timeout=0)


def _update_excel() -> None:
    if export_excel() is None:
        ui.notify("Could not update the Excel file - close it in Excel.", type="warning")


def _chips(title: str, items: list[str], color: str) -> None:
    if not items:
        return
    ui.label(title).classes("text-sm font-semibold text-slate-600")
    with ui.row().classes("gap-1"):
        for item in items:
            ui.chip(item, color=color).props("outline dense")


def _bullets(title: str, items: list[str], title_classes: str = "text-slate-600") -> None:
    if not items:
        return
    ui.label(title).classes(f"text-sm font-semibold {title_classes}")
    with ui.column().classes("gap-1"):
        for item in items:
            ui.label(f"• {item}").classes("text-sm")


def _open_link_button(text: str, url: str, **props) -> None:
    if safe_url(url):
        ui.button(text, icon="open_in_new", on_click=lambda: ui.navigate.to(url, new_tab=True), **props)


def _job_card(stored: StoredJob, preferences: SearchPreferences | None, on_open: Callable[[], None]) -> None:
    job, match = stored.scored.job, stored.scored.match
    card = ui.card().mark(f"job-{job.id}").classes("w-full cursor-pointer hover:shadow-lg transition-shadow")
    with card.on("click", on_open):
        with ui.row().classes("w-full items-center gap-4 no-wrap"):
            ui.circular_progress(match.score, max=100, size="56px", color=_score_color(match.score))
            with ui.column().classes("gap-0 grow min-w-0"):
                ui.label(job.title).classes("text-base font-semibold text-slate-900")
                ui.label(" · ".join(filter(None, [job.company, job.location]))).classes("text-sm text-slate-500")
            with ui.column().classes("items-end gap-1 shrink-0"):
                ui.badge(stored.status.value.capitalize(), color=_STATUS_COLORS[stored.status])
                fastest = stored.scored.fastest_commute
                if fastest:
                    over = _is_over_limit(stored, preferences)
                    ui.label(f"{fastest[1]} min").classes(f"text-sm {'text-red-700' if over else 'text-slate-500'}")
        ui.label(match.summary).classes("text-sm text-slate-700 line-clamp-2")
        if not match.fits_employment_type or match.red_flags:
            with ui.row().classes("gap-1"):
                if not match.fits_employment_type:
                    ui.chip("Wrong employment type", icon="warning", color="negative").props("outline dense")
                if match.red_flags:
                    count = len(match.red_flags)
                    ui.chip(f"{count} red flag{'s' if count > 1 else ''}", icon="flag", color="negative").props(
                        "outline dense"
                    )


def _open_job_dialog(stored: StoredJob, preferences: SearchPreferences | None, on_status_change: Callable) -> None:
    scored = stored.scored
    job, match = scored.job, scored.match

    def change_status(status: str) -> None:
        if set_status(job.id, JobStatus(status)):
            stored.status = JobStatus(status)
            _update_excel()
            on_status_change()

    async def write_letter() -> None:
        if _work_lock.locked():
            ui.notify(_BUSY_MESSAGE, type="warning")
            return
        assert preferences is not None  # the button is disabled without preferences
        # The dialog stays open during the run, so its progress and result can't get lost.
        dialog.props(add="persistent")
        close_button.disable()
        write_button.disable()
        result_area.clear()
        with result_area:
            with ui.row().classes("items-center gap-2"):
                ui.spinner(size="sm")
                status = ui.label("Reading your profile ...").classes("text-sm text-slate-600")
        try:
            async with _work_lock:
                with track_costs() as costs:
                    profile = await get_profile()
                    letter, reviews = await write_cover_letter(
                        profile, preferences, scored, (notes.value or "").strip(), progress=status.set_text
                    )
                # Saved before anything is shown: the letter is paid for, even if the tab is closed by now.
                path = save_cover_letter(letter, profile, preferences, scored)
        except Exception as exc:  # shown to the user - a failed run must not leave the dialog locked
            result_area.clear()
            _show_error("Cover letter", exc)
        else:
            result_area.clear()
            with result_area:
                last_review = reviews[-1]
                if last_review.approved:
                    ui.label("Approved by the reviewer").classes("text-sm font-semibold text-green-700")
                else:
                    _bullets(
                        "The reviewer did not approve the final version. Please check:",
                        last_review.unsupported_claims + last_review.feedback,
                        "text-red-700",
                    )
                with ui.card().classes("w-full bg-slate-50 shadow-none border border-slate-200"):
                    ui.label(letter.as_text()).classes("text-sm whitespace-pre-wrap")
                with ui.row().classes("items-center gap-3"):
                    ui.button("Download Word file", icon="download", on_click=lambda: ui.download.file(path))
                    ui.label(f"Saved to {path}").classes("text-xs text-slate-500 break-all")
                ui.label(costs.summary()).classes("text-xs text-slate-500")
        finally:
            dialog.props(remove="persistent")
            close_button.enable()
            write_button.enable()

    with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl gap-3"):
        dialog.on("hide", dialog.delete)

        with ui.row().classes("w-full items-start no-wrap gap-4"):
            ui.circular_progress(match.score, max=100, size="64px", color=_score_color(match.score))
            with ui.column().classes("gap-0 grow min-w-0"):
                ui.label(job.title).classes("text-lg font-semibold text-slate-900")
                ui.label(" · ".join(filter(None, [job.company, job.location]))).classes("text-sm text-slate-500")
                ui.label(f"Verdict: {match.verdict} · ID: {job.id}").classes("text-xs text-slate-500")
            close_button = ui.button(icon="close", on_click=dialog.close).props("flat round dense")

        with ui.row().classes("items-center gap-3"):
            ui.select(
                {status.value: status.value.capitalize() for status in JobStatus},
                value=stored.status.value,
                label="Status",
                on_change=lambda event: change_status(event.value),
            ).mark("job-status").props("outlined dense").classes("w-40")
            _open_link_button("Apply", job.application_url)
            _open_link_button("Job ad", job.url, color="secondary")

        if not match.fits_employment_type:
            ui.label("Not the employment type you are looking for.").classes("text-sm font-semibold text-red-700")
        ui.label(match.summary).classes("text-sm text-slate-800")
        if scored.commute_minutes:
            modes = " · ".join(f"{mode}: {minutes} min" for mode, minutes in scored.commute_minutes.items())
            limit = " (over your limit)" if _is_over_limit(stored, preferences) else ""
            ui.label(f"Commute: {modes}{limit}").classes("text-sm text-slate-600")
            if TravelMode.BICYCLE in scored.commute_minutes:
                ui.label(BICYCLE_WARNING).classes("text-xs text-slate-500")

        _chips("Matching skills", match.matching_skills, "positive")
        _chips("Missing skills", match.missing_skills, "warning")
        _bullets("Highlight in your letter", match.selling_points)
        _bullets("Red flags", match.red_flags, "text-red-700")

        if job.description:
            with ui.expansion("Full job ad").classes("w-full text-sm text-slate-600"):
                ui.label(job.description).classes("text-sm whitespace-pre-wrap")

        ui.separator()
        ui.label("Cover letter").classes("text-base font-semibold text-slate-900")
        notes = ui.textarea(
            label="Anything the letter should mention? (optional)",
            placeholder="e.g. available from 01.12.",
        ).props("outlined dense autogrow").classes("w-full")
        write_button = ui.button("Write cover letter", icon="edit_note", on_click=write_letter)
        if preferences is None:  # the sender address comes from the setup
            write_button.disable()
        result_area = ui.column().classes("w-full gap-2")

    dialog.open()


def index() -> None:
    ui.colors(primary="#2563eb", secondary="#475569", positive="#15803d", warning="#b45309", negative="#b91c1c")
    ui.query("body").classes("bg-slate-100")
    preferences = load_preferences()

    async def start_search() -> None:
        nonlocal preferences
        if _work_lock.locked():
            ui.notify(_BUSY_MESSAGE, type="warning")
            return
        assert preferences is not None  # the button is disabled without preferences
        search_button.disable()
        progress_text.set_text("Reading your profile ...")
        progress_card.set_visibility(True)
        try:
            async with _work_lock:
                with track_costs() as costs:
                    profile = await get_profile()
                    # Geocoding uses a blocking HTTP call - it must not freeze the page.
                    preferences = await asyncio.to_thread(ensure_home_coordinates, preferences)
                    progress_text.set_text("The scout is searching for postings ...")
                    outcome = await run_job_search(profile, preferences, progress=progress_text.set_text)
        except Exception as exc:  # shown to the user - the page stays usable for the next try
            _show_error("Job search", exc)
        else:
            _update_excel()
            result_card.clear()
            with result_card:
                ui.label(
                    f"Last search: {len(outcome.scored_jobs)} matching postings, {len(outcome.new_ids)} of them new"
                ).classes("font-semibold text-slate-900")
                ui.label(outcome.strategy).classes("text-sm text-slate-600")
                if outcome.failed:
                    ui.label(f"{outcome.failed} postings could not be assessed - see the console for details.").classes(
                        "text-sm text-red-700"
                    )
                with ui.row().classes("items-center gap-3"):
                    if outcome.report_path:
                        report_path = outcome.report_path
                        ui.button(
                            "Download report", icon="download", on_click=lambda: ui.download.file(report_path)
                        ).props("flat dense")
                    ui.label(costs.summary()).classes("text-xs text-slate-500")
            result_card.set_visibility(True)
            refresh_jobs()
        finally:
            progress_card.set_visibility(False)
            search_button.enable()

    def refresh_jobs() -> None:
        stats.refresh()
        job_list.refresh()

    @ui.refreshable
    def stats() -> None:
        jobs = load_jobs()
        figures = [
            ("Postings", len(jobs)),
            *((status.value.capitalize(), sum(stored.status == status for stored in jobs)) for status in
              (JobStatus.NEW, JobStatus.APPLIED, JobStatus.INTERVIEW)),
        ]
        with ui.row().classes("w-full gap-3"):
            for label, value in figures:
                with ui.card().classes("grow basis-32 gap-0 py-2"):
                    ui.label(str(value)).classes("text-2xl font-bold text-slate-900")
                    ui.label(label).classes("text-xs text-slate-500")

    @ui.refreshable
    def job_list() -> None:
        all_jobs = load_jobs()
        jobs = sort_jobs(filter_jobs(all_jobs, query.value or "", status_filter.value), sort_select.value)
        if not jobs:
            message = "No postings match your filters." if all_jobs else "No postings yet - start your first search."
            ui.label(message).classes("w-full text-center text-slate-500 py-8")
            return
        for stored in jobs:
            _job_card(stored, preferences, lambda stored=stored: open_job(stored))
        if any(TravelMode.BICYCLE in stored.scored.commute_minutes for stored in jobs):
            ui.label(BICYCLE_WARNING).classes("text-xs text-slate-500")

    def open_job(stored: StoredJob) -> None:
        # Inside the page column, not the card: refreshing the list must not delete an open dialog.
        with page:
            _open_job_dialog(stored, preferences, refresh_jobs)

    with ui.header().classes("items-center bg-white text-slate-900 shadow-sm px-4 py-2"):
        ui.icon("work_outline", size="sm", color="primary")
        ui.label("Application Agent").classes("text-lg font-semibold")
        ui.space()
        search_button = ui.button("Search new jobs", icon="search", on_click=start_search)
        if preferences is None:
            search_button.disable()

    with ui.column().classes("w-full max-w-5xl mx-auto gap-4") as page:
        if preferences is None:
            with ui.card().classes("w-full bg-amber-50 shadow-none border border-amber-300"):
                ui.label("No preferences yet").classes("font-semibold text-slate-900")
                ui.label("Run `uv run application-agent setup` once, then reload this page.").classes("text-sm")
        else:
            ui.label(
                f"Looking for: {preferences.employment_type} | {', '.join(preferences.target_roles)}"
            ).classes("text-sm text-slate-600")

        with ui.card().classes("w-full gap-2") as progress_card:
            ui.linear_progress(show_value=False).props("indeterminate")
            progress_text = ui.label().classes("text-sm text-slate-600")
        progress_card.set_visibility(False)

        result_card = ui.card().classes("w-full gap-1")
        result_card.set_visibility(False)

        stats()

        with ui.row().classes("w-full items-center gap-3"):
            query = ui.input(placeholder="Filter by title, company or location", on_change=lambda: job_list.refresh())
            query.props("outlined dense clearable bg-color=white").classes("grow basis-64")
            with query.add_slot("prepend"):
                ui.icon("search")
            status_filter = ui.select(_STATUS_FILTERS, value=ACTIVE, label="Status", on_change=lambda: job_list.refresh())
            status_filter.props("outlined dense bg-color=white").classes("w-36")
            sort_select = ui.select(_SORTS, value="score", label="Sort by", on_change=lambda: job_list.refresh())
            sort_select.props("outlined dense bg-color=white").classes("w-44")

        job_list()


def main() -> None:
    ui.page("/", title="Application Agent")(index)
    # 127.0.0.1: reachable from this computer only - the default would open it to the whole network.
    ui.run(host="127.0.0.1", port=UI_PORT, title="Application Agent", favicon="💼", reload=False)
