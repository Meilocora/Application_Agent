"""The job search workflow, independent of how the result is shown (console or web UI)."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agents import Runner, trace

from application_agent.context import JobSearchContext
from application_agent.costs import record_usage
from application_agent.documents import save_search_report
from application_agent.job_agents import job_scout
from application_agent.matching import match_jobs
from application_agent.models import CandidateProfile, ScoredJob, SearchPreferences, SearchResult
from application_agent.storage import load_jobs, save_jobs


@dataclass
class SearchOutcome:
    scored_jobs: list[ScoredJob]  # best first
    new_ids: set[str]  # postings assessed in this run, the others were already in the database
    strategy: str
    failed: int  # shortlisted postings that could not be assessed
    report_path: Path | None  # None if nothing was found


async def run_job_search(
    profile: CandidateProfile, preferences: SearchPreferences, progress: Callable[[str], object] = print
) -> SearchOutcome:
    """Search, assess the new postings and store them. ``progress`` receives status messages."""
    # One trace for the whole workflow instead of one per agent run.
    with trace("Job search"):
        context = JobSearchContext(profile=profile, preferences=preferences)
        result = await Runner.run(job_scout, "Find matching jobs for me.", context=context)
        record_usage(result)
        search: SearchResult = result.final_output
        progress(f"Strategy: {search.strategy}")

        # Drop ids the model may have invented - never trust LLM output blindly.
        shortlist = [context.postings[pick.job_id] for pick in search.picks if pick.job_id in context.postings]
        # Postings assessed in an earlier run are taken from the database instead of paying
        # for a new assessment. Their status (e.g. "applied") is kept.
        known = {stored.scored.job.id: stored.scored for stored in load_jobs([job.id for job in shortlist])}
        to_assess = [job for job in shortlist if job.id not in known]
        progress(
            f"{len(context.postings)} postings found, {len(shortlist)} shortlisted "
            f"({len(known)} already assessed earlier). Assessing ...\n"
        )

        new_jobs = await match_jobs(profile, preferences, to_assess)

    save_jobs(new_jobs)
    scored_jobs = sorted([*new_jobs, *known.values()], key=lambda s: s.match.score, reverse=True)
    new_ids = {scored.job.id for scored in new_jobs}
    report_path = save_search_report(scored_jobs, new_ids, search.strategy, preferences) if scored_jobs else None
    return SearchOutcome(scored_jobs, new_ids, search.strategy, len(to_assess) - len(new_jobs), report_path)
