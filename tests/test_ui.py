"""Tests for the web UI and the search workflow behind it. All LLM calls are mocked.

The `user` fixture of NiceGUI simulates a browser: no server and no real browser are needed.
"""

from types import SimpleNamespace

import pytest
from nicegui import ui
from nicegui.testing import User

from application_agent import search, storage
from application_agent import ui as app_ui
from application_agent.costs import track_costs
from application_agent.models import (
    CandidateProfile,
    CoverLetter,
    EmploymentType,
    JobMatch,
    JobPosting,
    JobStatus,
    LetterReview,
    ScoredJob,
    SearchPreferences,
    SearchResult,
    TravelMode,
)
from application_agent.search import SearchOutcome, run_job_search
from application_agent.storage import StoredJob, load_jobs, save_jobs, set_status

PREFERENCES = SearchPreferences(employment_type=EmploymentType.FULL_TIME, target_roles=["Developer"], address="12345 Town")
PROFILE = CandidateProfile(
    name="Test Person", headline="", location="", skills=[], languages=[], experience=[],
    education=[], projects=[], target_roles=[],
)  # fmt: skip


def scored(job_id: str, title: str, score: int = 80, commute: int | None = None, **job_fields) -> ScoredJob:
    return ScoredJob(
        job=JobPosting(id=job_id, title=title, company=f"{title} GmbH", url="https://example.com/ad", **job_fields),
        match=JobMatch(
            score=score, verdict="good", fits_employment_type=True, summary=f"Summary of {title}",
            matching_skills=[], missing_skills=[], selling_points=[], red_flags=[],
        ),  # fmt: skip
        commute_minutes={TravelMode.CAR: commute} if commute is not None else {},
    )


def stored(job: ScoredJob, status: JobStatus = JobStatus.NEW, found_at: str = "2026-10-01T08:00:00") -> StoredJob:
    return StoredJob(job, status, found_at)


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    """Nothing in this file may touch the real database, the Excel file or the output folder."""
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(app_ui, "export_excel", lambda: tmp_path / "jobs.xlsx")
    monkeypatch.setattr(app_ui, "load_preferences", lambda: PREFERENCES)


@pytest.fixture
async def page(user: User) -> User:
    ui.page("/")(app_ui.index)
    return user


# --- Helpers without a page ---


def test_filter_active_hides_finished_postings():
    jobs = [
        stored(scored("1", "A")),
        stored(scored("2", "B"), JobStatus.REJECTED),
        stored(scored("3", "C"), JobStatus.DISMISSED),
    ]
    assert [s.scored.job.id for s in app_ui.filter_jobs(jobs, "", app_ui.ACTIVE)] == ["1"]
    assert len(app_ui.filter_jobs(jobs, "", app_ui.ALL)) == 3
    assert [s.scored.job.id for s in app_ui.filter_jobs(jobs, "", "rejected")] == ["2"]


def test_filter_text_ignores_case_and_searches_company():
    jobs = [stored(scored("1", "Python Dev")), stored(scored("2", "Java Dev"))]
    assert [s.scored.job.id for s in app_ui.filter_jobs(jobs, " python dev gmbh ", app_ui.ALL)] == ["1"]


def test_sort_by_commute_puts_unknown_last():
    jobs = [stored(scored("1", "A")), stored(scored("2", "B", commute=50)), stored(scored("3", "C", commute=10))]
    assert [s.scored.job.id for s in app_ui.sort_jobs(jobs, "commute")] == ["3", "2", "1"]


def test_sort_newest_first():
    jobs = [stored(scored("1", "A"), found_at="2026-01-01"), stored(scored("2", "B"), found_at="2026-02-01")]
    assert [s.scored.job.id for s in app_ui.sort_jobs(jobs, "newest")] == ["2", "1"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com", "https://example.com"),
        ("HTTP://example.com", "HTTP://example.com"),
        ("javascript:alert(1)", ""),
        ("", ""),
    ],
)
def test_safe_url(url, expected):
    assert app_ui.safe_url(url) == expected


# --- The page ---


async def test_shows_postings_and_hides_finished_ones(page: User):
    save_jobs([scored("1", "Visible Job"), scored("2", "Rejected Job")])
    set_status("2", JobStatus.REJECTED)
    await page.open("/")
    await page.should_see("Visible Job")
    await page.should_not_see("Rejected Job")


async def test_empty_database_explains_the_next_step(page: User):
    await page.open("/")
    await page.should_see("No postings yet")


async def test_without_preferences_points_to_the_setup(page: User, monkeypatch):
    monkeypatch.setattr(app_ui, "load_preferences", lambda: None)
    await page.open("/")
    await page.should_see("application-agent setup")


async def test_dialog_changes_the_status(page: User):
    save_jobs([scored("1", "Some Job")])
    await page.open("/")
    page.find(marker="job-1").click()
    await page.should_see("Write cover letter")
    # Set directly: "Applied" also appears in the status filter and the figures on the page.
    status_select = next(iter(page.find(marker="job-status").elements))
    assert isinstance(status_select, ui.select)
    status_select.set_value("applied")
    assert load_jobs(["1"])[0].status == JobStatus.APPLIED


async def test_dialog_shows_no_button_for_unsafe_apply_link(page: User):
    save_jobs([scored("1", "Some Job", application_url="javascript:alert(1)")])
    await page.open("/")
    page.find(marker="job-1").click()
    await page.should_see("Job ad")
    await page.should_not_see("Apply")


async def test_writes_letter_and_reports_missing_approval(page: User, monkeypatch, tmp_path):
    save_jobs([scored("1", "Some Job")])
    calls = {}

    async def fake_profile():
        return PROFILE

    async def fake_write(profile, preferences, job, notes, progress):
        calls["notes"] = notes
        progress("Writing first draft ...")
        letter = CoverLetter(subject="My subject", salutation="Hello", paragraphs=["Body"], closing="Bye")
        return letter, [LetterReview(approved=False, unsupported_claims=["Invented claim"], feedback=[])]

    monkeypatch.setattr(app_ui, "get_profile", fake_profile)
    monkeypatch.setattr(app_ui, "write_cover_letter", fake_write)
    monkeypatch.setattr(app_ui, "save_cover_letter", lambda *_: tmp_path / "letter.docx")

    await page.open("/")
    page.find(marker="job-1").click()
    await page.should_see("Write cover letter")
    page.find(kind=ui.textarea).type("from December")
    page.find("Write cover letter").click()
    await page.should_see("My subject")
    await page.should_see("Invented claim")
    await page.should_see("Download Word file")
    assert calls["notes"] == "from December"


async def test_failed_letter_shows_error_and_can_be_retried(page: User, monkeypatch, caplog):
    save_jobs([scored("1", "Some Job")])

    async def broken_profile():
        raise FileNotFoundError("No profile documents found")

    monkeypatch.setattr(app_ui, "get_profile", broken_profile)
    await page.open("/")
    page.find(marker="job-1").click()
    await page.should_see("Write cover letter")
    page.find("Write cover letter").click()
    await page.should_see("No profile documents found")
    assert not app_ui._work_lock.locked()
    caplog.clear()  # the logged error is expected, the user fixture would fail the test because of it


async def test_search_shows_new_postings(page: User, monkeypatch):
    async def fake_profile():
        return PROFILE

    async def fake_search(profile, preferences, progress):
        progress("Searching ...")
        job = scored("1", "Found Job")
        save_jobs([job])
        return SearchOutcome([job], {"1"}, "Searched for developers", failed=2, report_path=None)

    monkeypatch.setattr(app_ui, "get_profile", fake_profile)
    monkeypatch.setattr(app_ui, "ensure_home_coordinates", lambda preferences: preferences)
    monkeypatch.setattr(app_ui, "run_job_search", fake_search)

    await page.open("/")
    page.find("Search new jobs").click()
    await page.should_see("Found Job")
    await page.should_see("Searched for developers")
    await page.should_see("2 postings could not be assessed")


async def test_only_one_paid_run_at_a_time(page: User, monkeypatch):
    async def must_not_run():
        raise AssertionError("started a second run")

    monkeypatch.setattr(app_ui, "get_profile", must_not_run)
    await page.open("/")
    async with app_ui._work_lock:
        page.find("Search new jobs").click()
        await page.should_see("still running")


# --- The workflow behind it ---


async def test_search_workflow_drops_invented_ids_and_reuses_assessments(monkeypatch, tmp_path):
    known, fresh = scored("known", "Known Job"), scored("fresh", "Fresh Job", score=95)
    save_jobs([known])
    assessed = {}

    async def fake_run(agent, prompt, context):
        context.postings.update({"known": known.job, "fresh": fresh.job})
        picks = [SimpleNamespace(job_id=job_id) for job_id in ("known", "fresh", "invented")]
        output = SearchResult.model_construct(picks=picks, strategy="My strategy")
        return SimpleNamespace(final_output=output)

    async def fake_match(profile, preferences, jobs):
        assessed["ids"] = [job.id for job in jobs]
        return [fresh]

    monkeypatch.setattr(search, "Runner", SimpleNamespace(run=fake_run))
    monkeypatch.setattr(search, "record_usage", lambda _: None)
    monkeypatch.setattr(search, "match_jobs", fake_match)
    monkeypatch.setattr(search, "save_search_report", lambda *_: tmp_path / "report.docx")

    messages: list[str] = []
    with track_costs():
        outcome = await run_job_search(PROFILE, PREFERENCES, progress=messages.append)

    assert assessed["ids"] == ["fresh"]  # "known" is not paid for twice, "invented" is dropped
    assert [job.job.id for job in outcome.scored_jobs] == ["fresh", "known"]
    assert outcome.new_ids == {"fresh"}
    assert outcome.failed == 0
    assert outcome.report_path == tmp_path / "report.docx"
    assert {job.scored.job.id for job in load_jobs()} == {"known", "fresh"}
    assert messages
