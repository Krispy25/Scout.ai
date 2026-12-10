"""Optional MCP server: lets Claude (Desktop or Code) use Scout.

Claude becomes the brain (careful reviews, tailored wording); Scout supplies the
hands (fetching, fast scoring, checking, PDFs, storage, form filling). Scout
never needs this to run.

Claude starts it once it's in Claude's settings (see README):
    .venv/bin/python -m jobhunt.mcp_server --config /path/to/config.yaml

Talks over stdio, so nothing may be printed to stdout; logs go to stderr.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from . import config
from .llm import Ollama
from .mcp_tools import ScoutTools

INSTRUCTIONS = """Scout is the user's local job-hunt app. It fetches jobs from company career
boards every hour, fast-scores each against the user's resume, and keeps everything
on the user's computer.

Typical flow: search_jobs -> get_job for the ones worth a closer look -> compare with
get_profile -> save_review so your review ranks the list in Scout -> tailor_resume with
your rewrites -> tell the user to open the job in Scout (open_in_scout link) to check
the resume and fill the application. Only call refresh_jobs if the user asks for fresh
jobs or the list is empty.

When rewriting, use only what the resume says: reword and reorder, never add a skill,
tool, number, employer or responsibility. Scout checks every rewrite and blocks ones
that add skills or numbers; report blocked ones to the user rather than retrying them
with invented facts. Leave salary, visa/sponsorship and legal answers to the user.
Scout never clicks Submit on an application; the user does."""


def _server_class():
    try:  # MCP Python SDK 2.x
        from mcp.server.mcpserver import MCPServer
        return MCPServer
    except ImportError:  # 1.x
        from mcp.server.fastmcp import FastMCP
        return FastMCP


def build_server(tools: ScoutTools):
    server = _server_class()("scout", instructions=INSTRUCTIONS)

    @server.tool()
    def refresh_jobs() -> dict:
        """Fetch new postings from the user's job sources and fast-score them.
        Can take a minute. Returns counts of fetched, new and closed jobs."""
        return tools.refresh_jobs()

    @server.tool()
    def search_jobs(text: str = "", min_score: float = 0, status: str = "", remote_only: bool = False,
                    sort: str = "score", limit: int = 20) -> list[dict]:
        """The user's jobs, best first. text: every word must match the title, company, location
        or description. min_score: 0-100. status: '' (all but hidden), new, saved, applied or hidden.
        sort: score, new (first seen) or posted. limit: 1-100. review_score is a careful review
        if one was saved; fast_score is Scout's quick match score."""
        return tools.search_jobs(text, min_score, status, remote_only, sort, limit)

    @server.tool()
    def get_job(job_id: str) -> dict:
        """Everything about one job: full description, apply link, fast-score breakdown (meaning
        match, skills matched and missing, fit checks), any saved review, the application state,
        and a link to open it in Scout's dashboard."""
        return tools.get_job(job_id)

    @server.tool()
    def get_profile() -> dict:
        """The user's resume (text, summary and every bullet by id) plus their target titles,
        locations, level and years of experience. Read before reviewing or tailoring."""
        return tools.get_profile()

    @server.tool()
    def save_review(job_id: str, score: float, verdict: str, strengths: list[str] | None = None,
                    gaps: list[str] | None = None, highlight: list[str] | None = None) -> dict:
        """Save your careful review of one job so it shows in Scout and ranks the list.
        score: 0-100 (90+ clearly qualified, 70-89 good fit, 50-69 stretch, under 50 poor fit).
        verdict: one sentence. strengths/gaps: up to 4 each. highlight: up to 3 resume items to
        lead with for this job. Judge only from what the resume shows."""
        return tools.save_review(job_id, score, verdict, strengths, gaps, highlight)

    @server.tool()
    def set_job_status(job_id: str, status: str) -> dict:
        """Mark a job new, saved, applied or hidden (hidden jobs drop out of the list)."""
        return tools.set_job_status(job_id, status)

    @server.tool()
    def tailor_resume(job_id: str, bullet_rewrites: dict[str, str] | None = None,
                      summary: str | None = None, pdf: bool = True) -> dict:
        """Make a tailored resume for one job. bullet_rewrites: {bullet id from get_profile: new
        text}; summary: optional new summary. Scout reorders bullets and skills for the job, checks
        each rewrite (no new skills, no new numbers, not much longer), keeps the ones that pass,
        and builds the PDF. Returns the files, blocked rewrites with reasons, and skill gaps it
        did not add. With no rewrites it only reorders."""
        return tools.tailor_resume(job_id, bullet_rewrites, summary, pdf)

    return server


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="jobhunt.mcp_server", description="Scout MCP server (stdio)")
    ap.add_argument("--config", default=os.environ.get("SCOUT_CONFIG", "config.yaml"))
    args = ap.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="scout: %(message)s")
    cfg = config.load(args.config)
    tools = ScoutTools(cfg, ollama=Ollama(cfg["ollama_url"]))
    build_server(tools).run(transport="stdio")


if __name__ == "__main__":
    main()
