"""Engagement labels for fractional, interim, and contract leadership roles.

The seniority and function filters are unchanged. Vendor titles stay blocked.
The ATS employment type is combined with the title, and the $200k floor is not
applied to non-annual pay or to non-perm roles.
"""
import json

import job_scraper


class _Resp:
    def __init__(self, payload=None, status=200, body=""):
        self.status_code = status
        self._payload = payload
        self.text = body if body or payload is None else json.dumps(payload)
        if payload is not None and not body:
            self.text = json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            err = job_scraper.requests.HTTPError(f"{self.status_code} Error")
            err.response = self
            raise err


# ----------------------------------------------------------------
# Title classification
# ----------------------------------------------------------------

def test_fractional_interim_and_contract_titles_stay_in_band_and_are_labeled():
    cases = [
        ("Fractional CFO", "fractional"),
        ("Fractional Chief Financial Officer", "fractional"),
        ("Interim CFO", "interim"),
        ("Interim Chief Financial Officer", "interim"),
        ("VP of Finance (Interim)", "interim"),
        ("Interim Director, Finance", "interim"),
        ("Contract VP of Finance", "contract"),
        ("VP of Finance, Contract", "contract"),
        ("Contractor - Head of Finance", "contract"),
        ("Head of FP&A (Fractional)", "fractional"),
    ]
    for title, engagement in cases:
        assert job_scraper.title_matches(title), title
        assert job_scraper.title_disqualified(title) is False, title
        assert job_scraper.classify_engagement(title) == engagement


def test_vendor_titles_stay_blocked_even_when_they_say_fractional_or_interim():
    blocked = [
        "CFO Consultant",
        "CFO Consultant - Digital Health",
        "Fractional CFO Consultant",
        "Consulting CFO",
        "Interim CFO Advisory",
        "Outsourced CFO",
        "Fractional CFO Solutions",
        "CFO Support",
    ]
    for title in blocked:
        assert job_scraper.title_disqualified(title), title


def test_part_time_and_temporary_are_not_a_new_bucket_and_band_is_unchanged():
    # Already kept when the seniority and function match. Still perm-equivalent.
    assert job_scraper.title_matches("Part-time VP of Finance")
    assert job_scraper.classify_engagement("Part-time VP of Finance") == "perm"
    assert job_scraper.title_matches("Temporary Head of Finance")
    assert job_scraper.classify_engagement("Temporary Head of Finance") == "perm"
    # Not widened to mid-level, part-time, or temporary roles outside the band.
    for title in (
        "Finance Manager",
        "Fractional Finance Manager",
        "Part-time Bookkeeper",
        "Temporary Accountant",
        "Contract Finance Manager",
        "Senior Software Engineer",
    ):
        assert job_scraper.title_matches(title) is False, title


def test_contracts_department_is_not_a_contract_engagement():
    assert job_scraper.engagement_from_title("Head of Contracts") is None
    assert job_scraper.classify_engagement("VP of Finance, Contracts") == "perm"


# ----------------------------------------------------------------
# ATS employment type mapping
# ----------------------------------------------------------------

def test_map_employment_type_known_ats_spellings():
    perm = [
        "Full-time", "Full time", "FullTime", "full_time", "FULLTIME",
        "Permanent", "Regular", "Part-time", "PartTime", "Temporary",
        "Intern", "Internship",
    ]
    for raw in perm:
        assert job_scraper.map_employment_type(raw) == "perm", raw
    assert job_scraper.map_employment_type("Contract") == "contract"
    assert job_scraper.map_employment_type("Contractor") == "contract"
    assert job_scraper.map_employment_type("CONTRACT") == "contract"
    assert job_scraper.map_employment_type("Fixed-term") == "contract"
    assert job_scraper.map_employment_type("Freelance") == "contract"
    assert job_scraper.map_employment_type("Fractional") == "fractional"
    assert job_scraper.map_employment_type("Interim") == "interim"
    assert job_scraper.map_employment_type("") is None
    assert job_scraper.map_employment_type(None) is None
    assert job_scraper.map_employment_type("Hybrid") is None
    assert job_scraper.map_employment_type("Short Term") is None


def test_title_signal_wins_over_ats_employment_type():
    assert job_scraper.classify_engagement("Fractional CFO", "PartTime") == "fractional"
    assert job_scraper.classify_engagement("Fractional CFO", "FullTime") == "fractional"
    assert job_scraper.classify_engagement("Interim CFO", "Contract") == "interim"
    assert job_scraper.classify_engagement("Contract VP of Finance", "Full-time") == "contract"
    assert job_scraper.classify_engagement("VP of Finance", "Contract") == "contract"
    assert job_scraper.classify_engagement("VP of Finance", "Contractor") == "contract"
    assert job_scraper.classify_engagement("VP of Finance", "") == "perm"
    assert job_scraper.classify_engagement("VP of Finance", "not a real type") == "perm"
    assert job_scraper.classify_engagement("VP of Finance", "Part-time") == "perm"
    assert job_scraper.classify_engagement("Head of Finance", "Temporary") == "perm"


def test_greenhouse_reads_employment_type_and_ignores_workplace_type(monkeypatch):
    payload = {"jobs": [
        {
            "title": "VP of Finance",
            "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
            "metadata": [
                {"name": "Workplace Type", "value": "Hybrid"},
                {"name": "Time Type", "value": "Full time"},
                {"name": "Employment Type", "value": "Contract"},
                {"name": "Salary Range", "value": "$250,000 - $300,000"},
            ],
        },
        {
            "title": "Controller",
            "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
            "metadata": [{"name": "Workplace Type", "value": "Remote"}],
        },
    ]}
    monkeypatch.setattr(job_scraper, "safe_get", lambda url, timeout=15: _Resp(payload))
    jobs = job_scraper.scrape_greenhouse("acme")
    assert jobs[0]["employment_type"] == "Contract"
    assert jobs[0]["salary_text"] == "$250,000 - $300,000"
    assert jobs[1]["employment_type"] == ""


def test_lever_reads_commitment_not_workplace(monkeypatch):
    payload = [{
        "text": "Head of Finance",
        "hostedUrl": "https://jobs.lever.co/acme/1",
        "categories": {"commitment": "Contract", "location": "New York", "workplaceType": "remote"},
        "workplaceType": "remote",
        "lists": [],
        "descriptionPlain": "",
    }]
    monkeypatch.setattr(job_scraper, "safe_get", lambda url, timeout=15: _Resp(payload))
    jobs = job_scraper.scrape_lever("acme")
    assert jobs[0]["employment_type"] == "Contract"
    assert jobs[0]["location"] == "New York"


def test_ashby_reads_employment_type(monkeypatch):
    class _Post:
        def json(self):
            return {"data": {"jobBoard": {"jobPostings": [
                {"id": "1", "title": "VP of Finance", "locationName": "Austin, TX",
                 "compensationTierSummary": "$180K – $220K", "employmentType": "Contract"},
            ]}}}

    monkeypatch.setattr(job_scraper.requests, "post", lambda *a, **k: _Post())
    jobs = job_scraper.scrape_ashby("acme")
    assert jobs[0]["employment_type"] == "Contract"
    assert job_scraper.classify_engagement(jobs[0]["title"], jobs[0]["employment_type"]) == "contract"


def test_ashby_retries_when_employment_type_field_is_rejected(monkeypatch):
    calls = []

    class _Post:
        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    def post(url, json=None, timeout=15):
        query = (json or {}).get("query") or ""
        calls.append("employmentType" in query)
        if "employmentType" in query:
            return _Post({"errors": [{"message": 'Cannot query field "employmentType" on type "JobPosting".'}]})
        return _Post({"data": {"jobBoard": {"jobPostings": [
            {"id": "9", "title": "Controller", "locationName": "Remote", "compensationTierSummary": None},
        ]}}})

    monkeypatch.setattr(job_scraper.requests, "post", post)
    jobs = job_scraper.scrape_ashby("acme")
    assert calls == [True, False]
    assert jobs[0]["title"] == "Controller"
    assert jobs[0]["employment_type"] == ""


def test_bamboohr_smartrecruiters_and_workday_employment_fields(monkeypatch):
    bamboo = {"result": [{
        "id": "4",
        "jobOpeningName": "VP of Finance",
        "employmentStatusLabel": "Contractor",
        "employmentType": None,
        "location": {"city": "Austin", "state": "TX"},
    }]}
    monkeypatch.setattr(job_scraper, "safe_get", lambda url, timeout=15: _Resp(bamboo))
    jobs = job_scraper.scrape_bamboohr("acme")
    assert jobs[0]["employment_type"] == "Contractor"

    sr = {"content": [{
        "id": "abc",
        "name": "Controller",
        "ref": "https://jobs.smartrecruiters.com/acme/abc",
        "location": {"city": "Austin", "region": "TX", "country": "US"},
        "typeOfEmployment": {"id": "contract", "label": "Contract"},
    }]}
    monkeypatch.setattr(job_scraper, "safe_get", lambda url, timeout=15: _Resp(sr))
    jobs = job_scraper.scrape_smartrecruiters("acme")
    assert jobs[0]["employment_type"] == "Contract"

    class _WD:
        status_code = 200

        def json(self):
            return {"total": 1, "jobPostings": [{
                "title": "Head of Finance",
                "locationsText": "Remote - US",
                "externalPath": "/job/hof",
                "bulletFields": ["Full time"],
            }]}

    monkeypatch.setattr(job_scraper.requests, "post", lambda *a, **k: _WD())
    jobs = job_scraper.scrape_workday("acme", "https://acme.wd5.myworkdayjobs.com/en-US/External")
    assert jobs[0]["employment_type"] == "Full time"
    assert jobs[0]["location"] == "Remote - US"


def test_rippling_without_an_employment_field_stays_blank(monkeypatch):
    payload = [{
        "name": "VP of Finance",
        "url": "https://app.rippling.com/jobs/acme/1",
        "uuid": "1",
        "workLocation": "Austin, TX",
        "department": "Finance",
    }]
    monkeypatch.setattr(job_scraper, "safe_get", lambda url, timeout=15: _Resp(payload))
    jobs = job_scraper.scrape_rippling("acme")
    assert jobs[0]["employment_type"] == ""
    assert job_scraper.classify_engagement(jobs[0]["title"], jobs[0]["employment_type"]) == "perm"


# ----------------------------------------------------------------
# Pay floor
# ----------------------------------------------------------------

def test_annual_floor_still_applies_to_perm_roles():
    assert job_scraper.salary_qualifies("$250,000")
    assert job_scraper.salary_qualifies("$175,000 - $200,000")
    assert not job_scraper.salary_qualifies("$150,000")
    assert not job_scraper.salary_qualifies("$155,000 – $170,000")
    assert job_scraper.salary_qualifies("")
    assert job_scraper.compensation_period("$200,000 per year") == "annual"
    assert not job_scraper.salary_qualifies("$180,000 per year ($90/hour)")


def test_non_annual_pay_is_not_compared_to_the_annual_floor():
    assert job_scraper.compensation_period("$150/hour") == "hourly"
    assert job_scraper.compensation_period("$1,500 per day") == "daily"
    assert job_scraper.compensation_period("$4,000/week") == "weekly"
    assert job_scraper.compensation_period("$15,000 per month retainer") == "monthly"
    assert job_scraper.salary_qualifies("$150/hour")
    assert job_scraper.salary_qualifies("$10,000 per hour")
    assert job_scraper.salary_qualifies("$1,500/day")
    assert job_scraper.salary_qualifies("$2,000 - $2,500 per day")
    assert job_scraper.salary_qualifies("$15,000/month")
    assert job_scraper.salary_qualifies("$12k monthly retainer")
    # No unit and under the floor still drops a perm role.
    assert not job_scraper.salary_qualifies("$15,000")


def test_non_perm_roles_are_not_dropped_by_the_salary_floor():
    assert job_scraper.salary_qualifies("$12,000", "fractional")
    assert job_scraper.salary_qualifies("$150,000", "interim")
    assert job_scraper.salary_qualifies("$80,000 per year", "contract")
    assert job_scraper.salary_qualifies("$15,000 per month", "fractional")


# ----------------------------------------------------------------
# What gets written
# ----------------------------------------------------------------

def _company():
    return {
        "id": 11,
        "name": "Acme",
        "website": "acme.com",
        "careers_url": "https://acme.com/careers",
        "ats_type": "generic",
        "ats_slug": None,
    }


def _run_scrape(monkeypatch, jobs):
    inserts, patches = [], []

    def fake_sb_get(table, params, limit=1000):
        if table == "companies" and "select" in params:
            return [_company()]
        return []

    monkeypatch.setattr(job_scraper, "sb_get", fake_sb_get)
    monkeypatch.setattr(job_scraper, "get_jobs_for_company", lambda _: jobs)
    monkeypatch.setattr(job_scraper.time, "sleep", lambda _: None)
    monkeypatch.setattr(job_scraper, "url_is_live", lambda url, timeout=8: True)
    monkeypatch.setattr(job_scraper, "sb_insert", lambda table, data: inserts.append((table, data)) or True)
    monkeypatch.setattr(job_scraper, "sb_patch", lambda table, filters, data: patches.append((table, filters, data)) or True)
    job_scraper.scrape_jobs("companies")
    return inserts, patches


def test_scrape_labels_and_keeps_non_perm_roles_inside_the_same_filters(monkeypatch):
    jobs = [
        {"title": "Fractional CFO", "location": "Remote - US",
         "salary_text": "$12,000 per month", "url": "https://acme.com/jobs/fractional",
         "employment_type": "Part-time"},
        {"title": "Interim VP of Finance", "location": "New York, NY",
         "salary_text": "$150,000", "url": "https://acme.com/jobs/interim",
         "employment_type": "Contract"},
        {"title": "VP of Finance", "location": "Austin, TX",
         "salary_text": "$260,000", "url": "https://acme.com/jobs/perm",
         "employment_type": "Contract"},
        {"title": "Fractional CFO Consultant", "location": "Remote - US",
         "salary_text": "$300,000", "url": "https://acme.com/jobs/vendor"},
        {"title": "Finance Manager", "location": "Remote - US",
         "salary_text": "$180,000", "url": "https://acme.com/jobs/manager"},
        {"title": "VP of Operations", "location": "Remote - US",
         "salary_text": "$140,000 - $180,000", "url": "https://acme.com/jobs/low"},
        {"title": "Part-time VP of Finance", "location": "Remote - US",
         "salary_text": "$250,000", "url": "https://acme.com/jobs/part-time"},
    ]
    inserts, _patches = _run_scrape(monkeypatch, jobs)
    saved = {row["url"]: row for table, row in inserts if table == "jobs"}
    assert set(saved) == {
        "https://acme.com/jobs/fractional",
        "https://acme.com/jobs/interim",
        "https://acme.com/jobs/perm",
        "https://acme.com/jobs/part-time",
    }
    assert saved["https://acme.com/jobs/fractional"]["engagement_type"] == "fractional"
    assert saved["https://acme.com/jobs/interim"]["engagement_type"] == "interim"
    assert saved["https://acme.com/jobs/perm"]["engagement_type"] == "contract"
    assert saved["https://acme.com/jobs/part-time"]["engagement_type"] == "perm"


def test_reseen_job_is_relabeled(monkeypatch):
    jobs = [{
        "title": "Interim CFO",
        "location": "Remote - US",
        "salary_text": "$250,000",
        "url": "https://acme.com/jobs/interim",
    }]
    inserts, patches = [], []

    def fake_sb_get(table, params, limit=1000):
        if table == "companies" and "select" in params:
            return [_company()]
        if table == "jobs" and params.get("url") == "eq.https://acme.com/jobs/interim":
            return [{"url": "https://acme.com/jobs/interim"}]
        return []

    monkeypatch.setattr(job_scraper, "sb_get", fake_sb_get)
    monkeypatch.setattr(job_scraper, "get_jobs_for_company", lambda _: jobs)
    monkeypatch.setattr(job_scraper.time, "sleep", lambda _: None)
    monkeypatch.setattr(job_scraper, "sb_insert", lambda table, data: inserts.append((table, data)) or True)
    monkeypatch.setattr(job_scraper, "sb_patch", lambda table, filters, data: patches.append((table, filters, data)) or True)
    job_scraper.scrape_jobs("companies")

    assert inserts == []
    job_updates = [data for table, _filters, data in patches if table == "jobs"]
    assert job_updates[0]["engagement_type"] == "interim"
    assert "last_seen" in job_updates[0]


def test_vc_mirror_carries_engagement_type(monkeypatch):
    company = {
        "id": 77,
        "company": "Portco",
        "domain": "portco.example",
        "careers_url": "https://jobs.portco.example",
        "ats_type": "generic",
        "ats_slug": None,
        "vc_names": ["Example VC"],
    }
    jobs = [{
        "title": "Fractional CFO",
        "location": "San Francisco, CA",
        "salary_text": "$1,500/day",
        "url": "https://jobs.portco.example/fcfo",
    }]
    inserts = []

    def fake_sb_get(table, params, limit=1000):
        if table == "vc_portfolio_companies" and "select" in params:
            return [company]
        return []

    monkeypatch.setattr(job_scraper, "sb_get", fake_sb_get)
    monkeypatch.setattr(job_scraper, "get_jobs_for_company", lambda _: jobs)
    monkeypatch.setattr(job_scraper.time, "sleep", lambda _: None)
    monkeypatch.setattr(job_scraper, "url_is_live", lambda url, timeout=8: True)
    monkeypatch.setattr(job_scraper, "sb_insert", lambda table, data: inserts.append((table, data)) or True)
    monkeypatch.setattr(job_scraper, "sb_patch", lambda table, filters, data: True)
    job_scraper.scrape_jobs("vc")

    by_table = {}
    for table, row in inserts:
        by_table.setdefault(table, []).append(row)
    assert by_table["vc_jobs"][0]["engagement_type"] == "fractional"
    assert by_table["jobs"][0]["engagement_type"] == "fractional"


def test_missing_engagement_column_is_omitted_and_the_scrape_continues(monkeypatch):
    job_scraper._TABLES_MISSING_ENGAGEMENT_TYPE.clear()
    calls = []
    missing = json.dumps({
        "code": "PGRST204",
        "message": "Could not find the 'engagement_type' column of 'jobs' in the schema cache",
    })

    def post(url, json=None, headers=None, timeout=15):
        calls.append(dict(json))
        if "engagement_type" in (json or {}):
            return _Resp(status=400, body=missing)
        return _Resp(status=201, body="")

    monkeypatch.setattr(job_scraper.requests, "post", post)
    assert job_scraper.sb_insert("jobs", {"title": "Fractional CFO", "engagement_type": "fractional"}) is True
    assert job_scraper.sb_insert("jobs", {"title": "Interim CFO", "engagement_type": "interim"}) is True
    assert [sorted(call) for call in calls] == [
        ["engagement_type", "title"],
        ["title"],
        ["title"],
    ]
    assert "jobs" in job_scraper._TABLES_MISSING_ENGAGEMENT_TYPE

    # A different failure that merely echoes the column name is not treated as a
    # missing column, and is not retried.
    job_scraper._TABLES_MISSING_ENGAGEMENT_TYPE.clear()
    calls.clear()

    def post_other(url, json=None, headers=None, timeout=15):
        calls.append(dict(json))
        return _Resp(status=500, body='{"message": "upstream timeout", "echo": "engagement_type"}')

    monkeypatch.setattr(job_scraper.requests, "post", post_other)
    assert job_scraper.sb_insert("jobs", {"title": "CFO", "engagement_type": "perm"}) is False
    assert len(calls) == 1
    job_scraper._TABLES_MISSING_ENGAGEMENT_TYPE.clear()


def test_missing_engagement_column_on_update_still_bumps_last_seen(monkeypatch):
    """A missing column must not fail the re-see update, or stale-close would
    drop a role that is still on the board."""
    job_scraper._TABLES_MISSING_ENGAGEMENT_TYPE.clear()
    calls = []
    missing = json.dumps({
        "code": "42703",
        "message": 'column "engagement_type" of relation "jobs" does not exist',
    })

    def patch(url, json=None, headers=None, timeout=15):
        calls.append(dict(json))
        if "engagement_type" in (json or {}):
            return _Resp(status=400, body=missing)
        return _Resp(status=200, body="")

    monkeypatch.setattr(job_scraper.requests, "patch", patch)
    ok = job_scraper.sb_patch(
        "jobs",
        {"url": "https://acme.com/jobs/1"},
        {"last_seen": "2026-12-02T00:00:00+00:00", "engagement_type": "interim"},
    )
    assert ok is True
    assert calls[0]["engagement_type"] == "interim"
    assert "engagement_type" not in calls[1]
    assert calls[1]["last_seen"] == "2026-12-02T00:00:00+00:00"
    job_scraper._TABLES_MISSING_ENGAGEMENT_TYPE.clear()
