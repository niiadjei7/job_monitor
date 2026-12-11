import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import job_monitor
import score


class FakeResponse:
    def __init__(self, data=None, content=b"", content_type="application/json", status=200):
        self._data = data
        self.content = content or (json.dumps(data).encode("utf-8") if data is not None else b"")
        self.headers = {"Content-Type": content_type}
        self.status_code = status
        self.text = self.content.decode("utf-8", errors="replace")

    def json(self):
        return self._data if self._data is not None else json.loads(self.content)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class AdapterTests(unittest.TestCase):
    def test_all_requested_platforms_are_registered(self):
        expected = {
            "greenhouse",
            "lever",
            "ashby",
            "workday",
            "icims",
            "smartrecruiters",
            "workable",
            "recruitee",
            "jobvite",
            "linkedin",
            "indeed",
            "ziprecruiter",
            "freehire",
        }
        self.assertEqual(expected, set(job_monitor.FETCHERS))

    @patch("job_monitor.time.sleep")
    @patch("job_monitor._get_json")
    def test_freehire_pages_dedupes_and_returns_company(self, get_json, _sleep):
        def job(slug, title="Software Engineer", closed=None):
            return {
                "public_slug": slug,
                "title": title,
                "url": f"https://boards.test/{slug}",
                "company": "Acme",
                "location": "New York, NY",
                "work_mode": "hybrid",
                "description": "Build APIs in Python.",
                "closed_at": closed,
            }

        get_json.side_effect = [
            {"data": [job("a"), job("b", closed="2026-11-01")], "meta": {"total": 3}},
            {"data": [job("c", "Backend &amp; API Engineer")], "meta": {"total": 3}},
            {"data": [job("a")], "meta": {"total": 1}},
        ]
        jobs = job_monitor.fetch_freehire(
            {"queries": ["q1", "q2"], "cities": ["New York"], "page_size": 2, "max_pages": 2}
        )

        self.assertEqual([j[0] for j in jobs], ["a", "c"])
        self.assertEqual(jobs[1][1], "Backend & API Engineer")
        self.assertEqual(jobs[0][3], "New York, NY, hybrid")
        self.assertEqual(jobs[0][6], "Acme")
        first_params = dict(get_json.call_args_list[0].kwargs["params"])
        self.assertEqual(first_params["q"], "q1")
        self.assertEqual(first_params["cities"], "New York")
        self.assertEqual(dict(get_json.call_args_list[1].kwargs["params"])["offset"], 2)

    @patch("job_monitor._get_json")
    def test_freehire_falls_back_to_apply_url_when_url_is_blank(self, get_json):
        get_json.return_value = {
            "data": [
                {"public_slug": "a", "title": "Data Analyst", "url": "",
                 "apply_url": "https://freehire.me/api/v1/go/a?src=web"},
                {"public_slug": "b", "title": "Data Analyst", "url": "https://boards.test/b",
                 "apply_url": "https://freehire.me/api/v1/go/b?src=web"},
            ],
            "meta": {"total": 2},
        }
        jobs = job_monitor.fetch_freehire({"queries": ["q"]})
        self.assertEqual([j[2] for j in jobs],
                         ["https://freehire.me/api/v1/go/a?src=web", "https://boards.test/b"])

    @patch("job_monitor._get_json")
    def test_greenhouse_lever_and_ashby_retain_locations_and_context(self, get_json):
        get_json.side_effect = [
            {
                "jobs": [
                    {
                        "id": 1,
                        "title": "Engineer",
                        "absolute_url": "https://greenhouse.test/1",
                        "location": {"name": "New York, NY"},
                        "departments": [{"name": "Infrastructure"}],
                    }
                ]
            },
            [
                {
                    "id": "2",
                    "text": "Developer",
                    "hostedUrl": "https://lever.test/2",
                    "categories": {
                        "location": "Jersey City, NJ",
                        "team": "Platform",
                        "department": "Engineering",
                    },
                    "workplaceType": "hybrid",
                }
            ],
            {
                "jobs": [
                    {
                        "id": "3",
                        "title": "Cloud Engineer",
                        "jobUrl": "https://ashby.test/3",
                        "location": "Remote - US",
                        "isRemote": True,
                        "team": "Cloud Engineering",
                    }
                ]
            },
        ]

        greenhouse_job = job_monitor.fetch_greenhouse({"slug": "acme"})[0]
        lever_job = job_monitor.fetch_lever({"slug": "acme"})[0]
        ashby_job = job_monitor.fetch_ashby({"slug": "acme"})[0]

        self.assertEqual(greenhouse_job[3:], ("New York, NY", "Infrastructure", ""))
        self.assertEqual(
            lever_job[3:], ("Jersey City, NJ, hybrid", "Platform, Engineering", "")
        )
        self.assertEqual(
            ashby_job[3:], ("Remote - US, Remote", "Cloud Engineering", "")
        )

    @patch("job_monitor._get_json")
    def test_smartrecruiters_paginates(self, get_json):
        get_json.side_effect = [
            {
                "content": [
                    {
                        "id": "1",
                        "name": "Engineer",
                        "location": {"city": "New York", "region": "NY"},
                    }
                ],
                "totalFound": 2,
            },
            {
                "jobAd": {
                    "sections": {
                        "jobDescription": {"text": "<p>Build reliable systems.</p>"}
                    }
                }
            },
            {
                "content": [{"id": "2", "name": "Developer"}],
                "totalFound": 2,
            },
            {"jobAd": {"sections": {"jobDescription": {"text": "Ship software."}}}},
        ]

        jobs = job_monitor.fetch_smartrecruiters({"slug": "acme"})

        self.assertEqual(
            jobs,
            [
                (
                    "1",
                    "Engineer",
                    "https://jobs.smartrecruiters.com/acme/1",
                    "New York, NY",
                    "",
                    "Build reliable systems.",
                ),
                (
                    "2",
                    "Developer",
                    "https://jobs.smartrecruiters.com/acme/2",
                    "",
                    "",
                    "Ship software.",
                ),
            ],
        )
        self.assertEqual(get_json.call_count, 4)

    @patch("job_monitor._get_json")
    def test_workable_uses_shortcode_and_public_url(self, get_json):
        get_json.return_value = {
            "jobs": [
                {
                    "shortcode": "ABC123",
                    "title": "Platform Engineer",
                    "url": "https://apply.workable.com/j/ABC123",
                    "country": "United States",
                    "locations": [
                        {"country": "United States", "countryCode": "US"}
                    ],
                    "telecommuting": True,
                }
            ]
        }

        jobs = job_monitor.fetch_workable({"slug": "acme"})

        self.assertEqual(
            jobs,
            [
                (
                    "ABC123",
                    "Platform Engineer",
                    "https://apply.workable.com/j/ABC123",
                    "United States, US, Remote",
                    "",
                    "",
                )
            ],
        )

    @patch("job_monitor._get_json")
    def test_recruitee_ignores_non_published_offers(self, get_json):
        get_json.return_value = {
            "offers": [
                {
                    "id": 10,
                    "title": "Backend Engineer",
                    "slug": "backend-engineer",
                    "careers_url": "https://jobs.acme.test/o/backend-engineer",
                    "status": "published",
                    "location": "Newark, NJ",
                },
                {"id": 11, "title": "Draft", "status": "draft"},
            ]
        }

        jobs = job_monitor.fetch_recruitee({"slug": "acme"})

        self.assertEqual(
            jobs,
            [
                (
                    "10",
                    "Backend Engineer",
                    "https://jobs.acme.test/o/backend-engineer",
                    "Newark, NJ",
                    "",
                    "",
                )
            ],
        )

    @patch("job_monitor.time.sleep")
    @patch("job_monitor.requests.get", return_value=FakeResponse({}, status=404))
    @patch("job_monitor.requests.post")
    def test_workday_paginates_and_builds_public_urls(self, post, _get, _sleep):
        post.side_effect = [
            FakeResponse(
                {
                    "total": 2,
                    "jobPostings": [
                        {
                            "title": "Engineer",
                            "externalPath": "/job/one",
                            "locationsText": "New York, NY",
                        }
                    ],
                }
            ),
            FakeResponse(
                {
                    "total": 0,
                    "jobPostings": [
                        {"title": "Developer", "externalPath": "/job/two"}
                    ],
                }
            ),
        ]
        source = {
            "ats": "workday",
            "host": "acme.wd5.myworkdayjobs.com",
            "tenant": "acme",
            "site": "Careers",
            "page_size": 1,
            "search_text": "junior",
        }

        jobs = job_monitor.fetch_workday(source)

        self.assertEqual(
            jobs,
            [
                (
                    "/job/one",
                    "Engineer",
                    "https://acme.wd5.myworkdayjobs.com/Careers/job/one",
                    "New York, NY",
                    "",
                    "",
                ),
                (
                    "/job/two",
                    "Developer",
                    "https://acme.wd5.myworkdayjobs.com/Careers/job/two",
                    "",
                    "",
                    "",
                ),
            ],
        )
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["searchText"], "junior")


    @patch("job_monitor.time.sleep")
    @patch("job_monitor.requests.get")
    @patch("job_monitor.requests.post")
    def test_workday_fetches_details_only_for_new_likely_postings(self, post, get, _sleep):
        post.return_value = FakeResponse(
            {
                "total": 3,
                "jobPostings": [
                    {"title": "Software Engineer I", "externalPath": "/job/known", "locationsText": "New York, NY"},
                    {"title": "Software Engineer I", "externalPath": "/job/new", "locationsText": "New York, NY"},
                    {"title": "Payroll Specialist", "externalPath": "/job/payroll", "locationsText": "New York, NY"},
                ],
            }
        )
        get.return_value = FakeResponse({"jobPostingInfo": {"jobDescription": "<p>Build APIs.</p>"}})
        source = {
            "ats": "workday",
            "host": "acme.wd5.myworkdayjobs.com",
            "tenant": "acme",
            "site": "Careers",
            "keyword_categories": {"SWE": {"title": ["software engineer"]}},
            "location_filter": {"include": ["New York"]},
        }

        jobs = job_monitor.fetch_workday(source, known_ids=["/job/known"])

        descriptions = {job[0]: job[5] for job in jobs}
        self.assertEqual(
            descriptions,
            {"/job/known": None, "/job/new": "Build APIs.", "/job/payroll": ""},
        )
        self.assertEqual(get.call_count, 1)
        self.assertTrue(get.call_args.args[0].endswith("/job/new"))

    ICIMS_SITEMAP = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://nursing-acme.icims.com/jobs/intro</loc></url>
  <url><loc>https://nursing-acme.icims.com/jobs/101/medical-surgical-rn%2c-7am-7%3a30pm/job</loc></url>
  <url><loc>https://nursing-acme.icims.com/jobs/102/rn-nurse-residency-program/job</loc></url>
  <url><loc>https://nursing-acme.icims.com/jobs/103/charge-nurse---icu/job</loc></url>
  <url><loc>https://nursing-acme.icims.com/jobs/104/patient-access-representative/job</loc></url>
  <url><loc>https://nursing-acme.icims.com/jobs/105/rn-residency---oncology/job</loc></url>
</urlset>"""

    @staticmethod
    def _icims_page(title, valid_through="2099-01-01T05:00:00.000Z"):
        posting = {
            "@context": "http://schema.org",
            "@type": "JobPosting",
            "title": title,
            "description": "<p>New graduates welcome. Active NJ RN license.</p>",
            "occupationalCategory": "Nursing",
            "validThrough": valid_through,
            "jobLocation": [
                {"address": {"addressLocality": "Newark", "addressRegion": "NJ", "addressCountry": "US"}}
            ],
        }
        return FakeResponse(
            content=(
                "<html><head><script type=\"application/ld+json\">"
                + json.dumps(posting)
                + "</script></head><body>layout we never read</body></html>"
            ).encode("utf-8"),
            content_type="text/html",
        )

    @patch("job_monitor.time.sleep")
    @patch("job_monitor.requests.get")
    def test_icims_reads_sitemap_and_structured_data_for_new_postings(self, get, _sleep):
        pages = {
            "/jobs/102/": self._icims_page("RN Nurse Residency Program"),
            "/jobs/105/": self._icims_page("RN Residency - Oncology", "2020-01-01T05:00:00.000Z"),
        }

        def respond(url, **kwargs):
            if url.endswith("/sitemap.xml"):
                return FakeResponse(content=self.ICIMS_SITEMAP, content_type="application/xml")
            for fragment, page in pages.items():
                if fragment in url:
                    return page
            raise AssertionError(f"unexpected request {url}")

        get.side_effect = respond
        source = {
            "ats": "icims",
            "host": "nursing-acme.icims.com",
            "keyword_categories": {"Nursing": {"title": ["rn", "registered nurse", "nurse resident"]}},
            "non_role_title_keywords": ["charge nurse"],
            "location_filter": {"include": ["NJ"]},
        }

        jobs = {job[0]: job for job in job_monitor.fetch_icims(source, known_ids=["101"])}

        self.assertEqual(set(jobs), {"101", "102", "103", "104", "105"})
        self.assertIsNone(jobs["101"][5])  # known: skipped, no request
        self.assertEqual(jobs["103"][5], "")  # title gate failed: no request
        self.assertEqual(jobs["104"][5], "")
        self.assertEqual(jobs["105"][5], "")  # expired: recorded, not evaluated
        self.assertEqual(
            jobs["102"],
            (
                "102",
                "RN Nurse Residency Program",
                "https://nursing-acme.icims.com/jobs/102/rn-nurse-residency-program/job",
                "Newark, NJ, US",
                "Nursing",
                "New graduates welcome. Active NJ RN license.",
            ),
        )
        requested = [call.args[0] for call in get.call_args_list]
        self.assertEqual(len(requested), 3)  # sitemap + 102 + 105
        self.assertEqual(get.call_args_list[1].kwargs["params"], {"in_iframe": 1})

    @patch("job_monitor.time.sleep")
    @patch("job_monitor.requests.get")
    def test_icims_caps_detail_requests_and_leaves_the_rest_for_next_run(self, get, _sleep):
        def respond(url, **kwargs):
            if url.endswith("/sitemap.xml"):
                return FakeResponse(content=self.ICIMS_SITEMAP, content_type="application/xml")
            return self._icims_page("Registered Nurse")

        get.side_effect = respond
        source = {
            "host": "https://nursing-acme.icims.com/jobs/search",
            "keyword_categories": {"Nursing": {"title": ["rn"]}},
            "max_details_per_run": 1,
        }

        ids = [job[0] for job in job_monitor.fetch_icims(source)]

        self.assertEqual(get.call_count, 2)
        self.assertIn("101", ids)
        self.assertNotIn("102", ids)  # over the cap: not recorded, fetched next run
        self.assertNotIn("105", ids)
        self.assertIn("104", ids)  # failed the title gate, needs no request
        self.assertIn("icims", job_monitor.KNOWN_ID_FETCHERS)
        self.assertIs(job_monitor.FETCHERS["icims"], job_monitor.fetch_icims)

    @patch("job_monitor.time.sleep")
    @patch("job_monitor.requests.get")
    def test_request_retries_once_on_rate_limit_and_timeout(self, get, sleep):
        limited = FakeResponse({}, status=429)
        limited.headers["Retry-After"] = "120"
        get.side_effect = [limited, FakeResponse({"ok": True})]
        self.assertEqual(job_monitor._get_json("https://ats.test/jobs"), {"ok": True})
        sleep.assert_called_with(job_monitor.MAX_RETRY_AFTER_SECONDS)

        get.side_effect = [requests.Timeout("slow"), FakeResponse({"ok": 2})]
        self.assertEqual(job_monitor._get_json("https://ats.test/jobs"), {"ok": 2})

        get.side_effect = [requests.Timeout("slow"), requests.Timeout("still slow")]
        with self.assertRaises(requests.Timeout):
            job_monitor._get_json("https://ats.test/jobs")

        get.side_effect = [FakeResponse({}, status=429), FakeResponse({}, status=429)]
        with self.assertRaises(requests.HTTPError):
            job_monitor._get_json("https://ats.test/jobs")

    def test_main_skips_postings_already_evaluated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            state_path = Path(temp_dir) / "state.json"
            config_path.write_text(
                "companies:\n"
                "  - name: Acme\n"
                "    ats: workday\n"
                "    tenant: acme\n"
                "    site: Careers\n"
                "    keywords: [software engineer]\n",
                encoding="utf-8",
            )
            state_path.write_text(json.dumps({"workday:acme": ["old"]}), encoding="utf-8")
            fetcher = Mock(
                return_value=[
                    ("old", "Software Engineer", "https://acme.test/old", "New York, NY", "", None),
                    ("new", "Software Engineer", "https://acme.test/new", "New York, NY", "", "Build APIs."),
                ]
            )
            with (
                patch.object(job_monitor, "CONFIG_PATH", config_path),
                patch.object(job_monitor, "STATE_PATH", state_path),
                patch.object(job_monitor, "PROFILE_PATH", Path(temp_dir) / "profile.yaml"),
                patch.object(job_monitor, "TRACKER_PATH", Path(temp_dir) / "tracker.csv"),
                patch.dict(job_monitor.FETCHERS, {"workday": fetcher}),
                patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.test/hook"}),
                patch("job_monitor.send_discord_notification") as notify,
                patch("job_monitor.time.sleep"),
            ):
                job_monitor.main()
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(fetcher.call_args.kwargs["known_ids"], ["old"])
        self.assertEqual([job[0] for job in notify.call_args.args[2]], ["Software Engineer"])
        self.assertEqual(saved["workday:acme"], ["new", "old"])
        self.assertEqual(saved["workday:acme:notified-v2"], ["new"])


class FeedTests(unittest.TestCase):
    def test_parses_rss_atom_and_jobvite_style_xml(self):
        rss = b"""
        <rss><channel><item><guid>rss-1</guid><title>RSS Engineer</title>
        <link>https://example.test/rss-1</link></item></channel></rss>
        """
        atom = b"""
        <feed xmlns="http://www.w3.org/2005/Atom"><entry><id>atom-1</id>
        <title>Atom Engineer</title><link href="https://example.test/atom-1" /></entry></feed>
        """
        jobvite = b"""
        <jobs><job><requisition-id>req-1</requisition-id><job-title>Jobvite Engineer</job-title>
        <detail-url>https://example.test/req-1</detail-url></job></jobs>
        """

        self.assertEqual(
            job_monitor._parse_xml_jobs(rss),
            [("rss-1", "RSS Engineer", "https://example.test/rss-1", "", "", "")],
        )
        self.assertEqual(
            job_monitor._parse_xml_jobs(atom),
            [("atom-1", "Atom Engineer", "https://example.test/atom-1", "", "", "")],
        )
        self.assertEqual(
            job_monitor._parse_xml_jobs(jobvite),
            [("req-1", "Jobvite Engineer", "https://example.test/req-1", "", "", "")],
        )

    def test_parses_common_json_feed_shapes(self):
        data = {
            "results": [
                {
                    "jobId": 123,
                    "jobTitle": "Cloud Engineer",
                    "jobUrl": "https://example.test/123",
                    "location": "Remote - US",
                }
            ]
        }
        self.assertEqual(
            job_monitor._parse_json_jobs(data),
            [("123", "Cloud Engineer", "https://example.test/123", "Remote - US", "", "")],
        )

    @patch("job_monitor.requests.get")
    def test_feed_url_can_come_from_a_secret(self, get):
        get.return_value = FakeResponse(
            content=b"<rss><channel><item><guid>1</guid><title>Engineer</title></item></channel></rss>",
            content_type="application/rss+xml",
        )
        source = {
            "platform": "indeed",
            "feed_url_env": "TEST_APPROVED_FEED_URL",
        }

        with patch.dict(os.environ, {"TEST_APPROVED_FEED_URL": "https://feed.test/token"}):
            jobs = job_monitor.fetch_authorized_feed(source)

        self.assertEqual(jobs[0][:2], ("1", "Engineer"))
        self.assertEqual(get.call_args.args[0], "https://feed.test/token")


class ZipRecruiterTests(unittest.TestCase):
    def test_maps_simple_config_to_the_advertised_schema(self):
        source = {
            "query": "software engineer",
            "location": "Philadelphia, PA",
            "radius": 25,
        }
        schema = {
            "properties": {
                "search": {"type": "string"},
                "location": {"type": "string"},
                "radius_miles": {"type": "number"},
            },
            "required": ["search"],
        }

        self.assertEqual(
            job_monitor._ziprecruiter_arguments(source, schema),
            {
                "search": "software engineer",
                "location": "Philadelphia, PA",
                "radius_miles": 25,
            },
        )

    def test_parses_structured_mcp_results(self):
        result = {
            "structuredContent": {
                "jobs": [
                    {
                        "job_id": "zip-1",
                        "title": "Python Developer",
                        "job_url": "https://zip.test/zip-1",
                        "location": "New York, NY",
                    }
                ]
            }
        }
        self.assertEqual(
            job_monitor._parse_mcp_jobs(result),
            [
                (
                    "zip-1",
                    "Python Developer",
                    "https://zip.test/zip-1",
                    "New York, NY",
                    "",
                    "",
                )
            ],
        )


class ConfigurationTests(unittest.TestCase):
    def test_checked_in_config_excludes_unavailable_sources(self):
        sources = job_monitor.load_config()
        enabled_sources = [
            source for source in sources if source.get("enabled", True) is not False
        ]
        enabled_providers = {
            source.get("ats") or source.get("platform") for source in enabled_sources
        }

        self.assertTrue(enabled_sources)
        self.assertTrue(
            enabled_providers.isdisjoint(
                {"jobvite", "linkedin", "indeed", "ziprecruiter"}
            )
        )
        for source in enabled_sources:
            self.assertTrue(source.get("keyword_categories"))
            self.assertTrue(source.get("early_career_keywords"))
            exclude_keywords = {
                keyword.lower() for keyword in source.get("exclude_keywords", [])
            }
            self.assertTrue({"senior", "staff", "principal", "manager"}.issubset(exclude_keywords))
            location_filter = source.get("location_filter", {})
            self.assertTrue(location_filter.get("include"))
            self.assertTrue(location_filter.get("include_remote"))
            self.assertEqual(
                {term.lower() for term in location_filter.get("remote_include", [])},
                {"united states", "usa", "us"},
            )
            self.assertFalse(location_filter.get("allow_unknown"))
            self.assertTrue(location_filter.get("allow_unspecified_remote"))

        configured_names = {source["name"] for source in enabled_sources}
        # Its Ashby board has returned 404 since 2026-10-28.
        self.assertNotIn("Beacon Software", configured_names)
        self.assertTrue(
            {
                "Palantir",
                "Confido",
                "Giga",
                "Handshake",
                "WHOOP",
                "Lightfield",
                "Traba",
            }.issubset(configured_names)
        )
        # Workday answers 429 to GitHub's runners since 2026-11-16; freehire
        # covers these employers instead.
        self.assertTrue(
            {"Workday", "Leidos", "Globus Medical", "Acrisure"}.isdisjoint(configured_names)
        )

    def test_load_config_combines_companies_and_searches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            config_path.write_text(
                "source_defaults:\n  exclude_keywords: [senior]\n"
                "companies:\n  - {name: Acme, ats: greenhouse, slug: acme}\n"
                "searches:\n  - {name: Search, platform: ziprecruiter, id: search}\n",
                encoding="utf-8",
            )
            with patch.object(job_monitor, "CONFIG_PATH", config_path):
                sources = job_monitor.load_config()

        self.assertEqual([source["name"] for source in sources], ["Acme", "Search"])
        self.assertEqual(sources[0]["exclude_keywords"], ["senior"])
        self.assertEqual(sources[1]["exclude_keywords"], ["senior"])

    def test_explicit_id_keeps_multiple_searches_separate(self):
        one = {"id": "backend-philly", "platform": "ziprecruiter"}
        two = {"id": "frontend-remote", "platform": "ziprecruiter"}
        self.assertNotEqual(
            job_monitor._state_key(one, "ziprecruiter"),
            job_monitor._state_key(two, "ziprecruiter"),
        )


class EndToEndTests(unittest.TestCase):
    @patch("job_monitor.requests.post")
    def test_discord_backfill_is_sent_in_complete_chunks(self, post):
        post.return_value = FakeResponse(status=204)
        jobs = [
            (f"Engineer {index}", f"https://jobs.test/{index}")
            for index in range(21)
        ]

        with patch("job_monitor.time.sleep") as sleep:
            job_monitor.send_discord_notification(
                "https://discord.test/hook", "Acme", jobs
            )

        self.assertEqual(post.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        delivered = "\n".join(
            call.kwargs["json"]["content"] for call in post.call_args_list
        )
        self.assertIn("Engineer 0", delivered)
        self.assertIn("Engineer 20", delivered)

    @patch("job_monitor.requests.post")
    def test_discord_notification_includes_category_tags(self, post):
        post.return_value = FakeResponse(status=204)

        job_monitor.send_discord_notification(
            "https://discord.test/hook",
            "Acme",
            [
                (
                    "Software Engineer I",
                    "https://jobs.test/one",
                    ["DevOps", "AWS/Cloud"],
                )
            ],
        )

        self.assertEqual(
            post.call_args.kwargs["json"]["content"],
            "**1 new posting(s) from Acme**\n"
            "- [DevOps] [AWS/Cloud] [Software Engineer I](https://jobs.test/one)",
        )

    @patch("job_monitor.requests.post")
    def test_discord_notification_formats_scores_cleanly(self, post):
        post.return_value = FakeResponse(status=204)

        job_monitor.send_discord_notification(
            "https://discord.test/hook",
            "Acme",
            [
                (
                    "Platform Engineer",
                    "https://jobs.test/one",
                    ["DevOps"],
                    72,
                    "DevOps, location",
                )
            ],
        )

        self.assertEqual(
            post.call_args.kwargs["json"]["content"],
            "**1 new posting(s) from Acme**\n"
            "- **72/100** [DevOps] [Platform Engineer](https://jobs.test/one) - DevOps, location",
        )

    def test_keyword_matching_uses_word_boundaries_for_job_levels(self):
        self.assertTrue(
            job_monitor.matches_keywords("Software Engineer I", ["software engineer i"])
        )
        self.assertFalse(
            job_monitor.matches_keywords("Software Engineer II", ["software engineer i"])
        )
        self.assertTrue(
            job_monitor.matches_keywords("Junior DevOps Engineer", ["junior"])
        )
        self.assertTrue(
            job_monitor.matches_keywords(
                "Databricks Full Stack Developer", ["developer", "full stack"]
            )
        )
        self.assertFalse(
            job_monitor.matches_keywords(
                "Senior Software Engineer", ["engineer"], ["senior", "staff"]
            )
        )
        self.assertFalse(
            job_monitor.matches_keywords(
                "Staff/Lead Platform Engineer", ["engineer"], ["staff", "lead"]
            )
        )
        self.assertFalse(
            job_monitor.matches_keywords(
                "Engineering Manager", ["engineering"], ["manager"]
            )
        )

    def test_category_match_requires_an_early_career_signal(self):
        categories = {
            "DevOps": {
                "title": ["devops", "platform engineer"],
                "context": ["platform", "infrastructure"],
            }
        }
        early_career = ["junior", "associate", "engineer i"]
        excluded = ["senior", "staff", "manager"]

        self.assertEqual(
            job_monitor.matches_keywords(
                "Software Engineer I",
                categories,
                exclude_keywords=excluded,
                context="Infrastructure",
                early_career_keywords=early_career,
            ),
            ["DevOps"],
        )
        self.assertEqual(
            job_monitor.matches_keywords(
                "Senior Associate Platform Engineer",
                categories,
                exclude_keywords=excluded,
                early_career_keywords=early_career,
            ),
            [],
        )
        self.assertEqual(
            job_monitor.matches_keywords(
                "Associate Account Executive",
                categories,
                exclude_keywords=excluded,
                early_career_keywords=early_career,
            ),
            [],
        )

    def test_location_filter_keeps_ny_nj_and_generic_us_remote_jobs(self):
        location_filter = {
            "include": [
                "New York",
                "New York, NY",
                "New York City",
                "Brooklyn",
                "New Jersey",
                "NJ",
                "Newark",
            ],
            "include_remote": True,
            "remote_include": ["United States", "USA", "US"],
            "allow_unspecified_remote": True,
            "allow_unknown": False,
        }

        self.assertTrue(job_monitor.matches_location("New York, NY", location_filter))
        self.assertTrue(job_monitor.matches_location("Brooklyn, New York", location_filter))
        self.assertTrue(job_monitor.matches_location("Newark, NJ", location_filter))
        self.assertTrue(
            job_monitor.matches_location(
                "New York, NY; San Francisco, CA", location_filter
            )
        )
        self.assertTrue(job_monitor.matches_location("Remote - United States", location_filter))
        self.assertTrue(
            job_monitor.matches_location(
                "Remote - US, Remote - Canada", location_filter
            )
        )
        self.assertFalse(job_monitor.matches_location("San Francisco, CA", location_filter))
        self.assertFalse(job_monitor.matches_location("Newark, DE", location_filter))
        self.assertFalse(job_monitor.matches_location("Remote - California", location_filter))
        self.assertFalse(job_monitor.matches_location("Remote - Canada", location_filter))
        self.assertFalse(job_monitor.matches_location("Remote, Poland, PL", location_filter))
        self.assertFalse(
            job_monitor.matches_location("Remote - European Union", location_filter)
        )
        self.assertTrue(job_monitor.matches_location("Remote", location_filter))
        self.assertFalse(job_monitor.matches_location("", location_filter))

    def test_salary_parser_requires_money_context(self):
        self.assertIsNone(score.parse_salary_low("This role offers a 401k retirement match."))
        self.assertIsNone(
            score.parse_salary_low("Minimum of 20 years combined industry experience.")
        )
        self.assertIsNone(
            score.parse_salary_low("Team of 12 engineers across 24/7 on-call rotations.")
        )
        self.assertEqual(
            score.parse_salary_low("The salary range for this role is $95,000-$120,000."),
            95000,
        )
        self.assertEqual(
            score.parse_salary_low("Compensation: 95k to 120k annually."),
            95000,
        )

    def test_rejection_reasons_include_scoring_and_eligibility_gates(self):
        reasons = job_monitor._rejection_reasons(
            {
                "score": 35,
                "failed": ["skills", "location"],
                "veto": False,
            },
            threshold=45,
            has_eligibility_signal=False,
        )

        self.assertEqual(
            reasons,
            [
                "skills",
                "location",
                "score below threshold: 35 < 45",
                "no role category in title or team",
            ],
        )

    def test_main_filters_notifies_and_persists_all_current_ids(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            state_path = Path(temp_dir) / "state.json"
            profile_path = Path(temp_dir) / "profile.yaml"
            tracker_path = Path(temp_dir) / "job_search_tracker.csv"
            config_path.write_text(
                "companies:\n"
                "  - name: Acme\n"
                "    ats: greenhouse\n"
                "    slug: acme\n"
                "    keywords: [engineer]\n"
                "    exclude_keywords: [senior]\n"
                "    location_filter:\n"
                "      include: ['New York, NY', NJ]\n"
                "      include_remote: true\n"
                "      remote_include: [United States, USA, US]\n"
                "      allow_unknown: false\n",
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps({"greenhouse:acme": ["old", "existing-match"]}),
                encoding="utf-8",
            )
            fetcher = Mock(
                return_value=[
                    ("old", "Sales", "https://jobs.test/old", "New York, NY"),
                    (
                        "existing-match",
                        "Cloud Engineer",
                        "https://jobs.test/existing-match",
                        "New York, NY",
                    ),
                    (
                        "new",
                        "Platform Engineer",
                        "https://jobs.test/new",
                        "New York, NY",
                    ),
                    (
                        "wrong-location",
                        "Backend Engineer",
                        "https://jobs.test/wrong-location",
                        "San Francisco, CA",
                    ),
                    (
                        "filtered",
                        "Account Executive",
                        "https://jobs.test/filtered",
                        "New York, NY",
                    ),
                    (
                        "senior",
                        "Senior Software Engineer",
                        "https://jobs.test/senior",
                        "New York, NY",
                    ),
                ]
            )

            with (
                patch.object(job_monitor, "CONFIG_PATH", config_path),
                patch.object(job_monitor, "STATE_PATH", state_path),
                patch.object(job_monitor, "PROFILE_PATH", profile_path),
                patch.object(job_monitor, "TRACKER_PATH", tracker_path),
                patch.dict(job_monitor.FETCHERS, {"greenhouse": fetcher}),
                patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.test/hook"}),
                patch("job_monitor.send_discord_notification") as notify,
                patch("job_monitor.time.sleep"),
            ):
                job_monitor.main()

                notify.assert_called_once_with(
                    "https://discord.test/hook",
                    "Acme",
                    [
                        (
                            "Cloud Engineer",
                            "https://jobs.test/existing-match",
                            ["General"],
                            55,
                            "General, location",
                        ),
                        (
                            "Platform Engineer",
                            "https://jobs.test/new",
                            ["General"],
                            55,
                            "General, location",
                        ),
                    ],
                )
                notify.reset_mock()
                job_monitor.main()
                notify.assert_not_called()

            saved = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(
            saved["greenhouse:acme"],
            [
                "existing-match",
                "filtered",
                "new",
                "old",
                "senior",
                "wrong-location",
            ],
        )
        self.assertEqual(
            saved["greenhouse:acme:notified-v2"],
            ["existing-match", "new"],
        )

    def test_debug_mode_logs_each_rejection_and_source_summary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            state_path = Path(temp_dir) / "state.json"
            profile_path = Path(temp_dir) / "profile.yaml"
            tracker_path = Path(temp_dir) / "job_search_tracker.csv"
            config_path.write_text(
                "companies:\n"
                "  - name: Acme\n"
                "    ats: greenhouse\n"
                "    slug: acme\n"
                "    keywords: [engineer]\n",
                encoding="utf-8",
            )
            state_path.write_text("{}", encoding="utf-8")
            fetcher = Mock(
                return_value=[
                    (
                        "rejected",
                        "Account Executive",
                        "https://jobs.test/rejected",
                        "Remote",
                    )
                ]
            )

            with (
                patch.object(job_monitor, "CONFIG_PATH", config_path),
                patch.object(job_monitor, "STATE_PATH", state_path),
                patch.object(job_monitor, "PROFILE_PATH", profile_path),
                patch.object(job_monitor, "TRACKER_PATH", tracker_path),
                patch.dict(job_monitor.FETCHERS, {"greenhouse": fetcher}),
                patch.dict(
                    os.environ,
                    {
                        "DISCORD_WEBHOOK_URL": "https://discord.test/hook",
                        "DEBUG_REJECTIONS": "true",
                    },
                    clear=True,
                ),
                patch("job_monitor.send_discord_notification") as notify,
                patch("job_monitor.time.sleep"),
                patch("builtins.print") as output,
            ):
                job_monitor.main()

        rendered = [
            " ".join(str(value) for value in call.args)
            for call in output.call_args_list
        ]
        self.assertTrue(
            any(
                "DEBUG REJECT [Acme]" in line
                and '"no role category in title or team"' in line
                and '"score below threshold: 15 < 45"' in line
                for line in rendered
            )
        )
        self.assertTrue(
            any(
                "DEBUG SUMMARY [Acme] fetched=1 eligible=0 rejected=1" in line
                for line in rendered
            )
        )
        notify.assert_not_called()

    def test_profile_only_description_match_is_not_enough_to_notify(self):
        source = {
            "keyword_categories": {
                "AWS/Cloud": {
                    "title": ["aws", "cloud engineer"],
                    "context": ["aws", "cloud engineering"],
                }
            },
            "early_career_keywords": ["junior", "entry level"],
            "exclude_keywords": ["senior"],
        }
        profile = {"skills": {"aws_cloud": ["cloud"]}}

        result = score.score_job(
            "Customer Success Specialist",
            "New York, NY",
            "",
            "You will help customers adopt our cloud platform.",
            source,
            profile,
            location_matches=True,
        )

        self.assertEqual(result["categories"], ["AWS/Cloud"])
        self.assertFalse(result["strong_category_match"])
        self.assertNotIn("early-career", result["matched"])
        self.assertFalse(job_monitor._has_eligibility_signal(result))

    def test_same_posting_from_two_sources_alerts_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            state_path = Path(temp_dir) / "state.json"
            config_path.write_text(
                "companies:\n"
                "  - name: Acme\n"
                "    ats: greenhouse\n"
                "    slug: acme\n"
                "    keywords: [software engineer]\n"
                "searches:\n"
                "  - id: agg\n"
                "    name: Aggregator\n"
                "    ats: lever\n"
                "    aggregator: true\n"
                "    keywords: [software engineer]\n",
                encoding="utf-8",
            )
            state_path.write_text("{}", encoding="utf-8")
            ats = Mock(return_value=[("a1", "Software Engineer", "https://acme.test/a1", "New York, NY")])
            agg = Mock(
                return_value=[
                    ("x1", "Software Engineer", "https://agg.test/x1", "New York, NY", "", "", "Acme, Inc."),
                    ("x2", "Software Engineer", "https://agg.test/x2", "New York, NY", "", "", "Other Co"),
                ]
            )
            with (
                patch.object(job_monitor, "CONFIG_PATH", config_path),
                patch.object(job_monitor, "STATE_PATH", state_path),
                patch.object(job_monitor, "PROFILE_PATH", Path(temp_dir) / "profile.yaml"),
                patch.object(job_monitor, "TRACKER_PATH", Path(temp_dir) / "tracker.csv"),
                patch.dict(job_monitor.FETCHERS, {"greenhouse": ats, "lever": agg}),
                patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.test/hook"}),
                patch("job_monitor.send_discord_notification") as notify,
                patch("job_monitor.time.sleep"),
            ):
                job_monitor.main()
            sent = {call.args[1]: [job[0] for job in call.args[2]] for call in notify.call_args_list}
            saved = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertEqual(sent["Acme"], ["Software Engineer"])
        self.assertEqual(sent["Aggregator"], ["Software Engineer @ Other Co"])
        self.assertIn("x1", saved["lever:agg:notified-v2"])
        self.assertIn("acme|software engineer", saved[job_monitor.POSTING_KEYS_STATE_KEY])

    def test_excluded_companies_and_mid_level_digits_are_not_notified(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            config_path.write_text(
                "searches:\n"
                "  - id: agg\n"
                "    name: Aggregator\n"
                "    ats: lever\n"
                "    aggregator: true\n"
                "    keywords: [software engineer]\n"
                "    exclude_keywords: [engineer 2, l2]\n"
                "    exclude_companies: [Jobgether]\n",
                encoding="utf-8",
            )
            agg = Mock(
                return_value=[
                    ("j1", "Software Engineer", "https://agg.test/j1", "Remote - US", "", "", "Jobgether"),
                    ("j2", "Software Engineer 2", "https://agg.test/j2", "Remote - US", "", "", "Acme"),
                    ("j3", "Software Engineer (L2)", "https://agg.test/j3", "Remote - US", "", "", "Acme"),
                    ("j4", "Software Engineer 2026 New Grad", "https://agg.test/j4", "Remote - US", "", "", "Acme"),
                ]
            )
            with (
                patch.object(job_monitor, "CONFIG_PATH", config_path),
                patch.object(job_monitor, "STATE_PATH", Path(temp_dir) / "state.json"),
                patch.object(job_monitor, "PROFILE_PATH", Path(temp_dir) / "profile.yaml"),
                patch.object(job_monitor, "TRACKER_PATH", Path(temp_dir) / "tracker.csv"),
                patch.dict(job_monitor.FETCHERS, {"lever": agg}),
                patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.test/hook"}),
                patch("job_monitor.send_discord_notification") as notify,
                patch("job_monitor.time.sleep"),
            ):
                job_monitor.main()
        sent = [job[0] for job in notify.call_args.args[2]]
        self.assertEqual(sent, ["Software Engineer 2026 New Grad @ Acme"])

    def test_quiet_first_run_records_backlog_without_alerting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "companies.yaml"
            state_path = Path(temp_dir) / "state.json"
            config_path.write_text(
                "searches:\n"
                "  - id: agg\n"
                "    name: Aggregator\n"
                "    ats: lever\n"
                "    aggregator: true\n"
                "    quiet_first_run: true\n"
                "    keywords: [software engineer]\n",
                encoding="utf-8",
            )
            state_path.write_text("{}", encoding="utf-8")
            agg = Mock(return_value=[("j1", "Software Engineer", "https://agg.test/j1", "Remote - US", "", "", "Acme")])
            with (
                patch.object(job_monitor, "CONFIG_PATH", config_path),
                patch.object(job_monitor, "STATE_PATH", state_path),
                patch.object(job_monitor, "PROFILE_PATH", Path(temp_dir) / "profile.yaml"),
                patch.object(job_monitor, "TRACKER_PATH", Path(temp_dir) / "tracker.csv"),
                patch.dict(job_monitor.FETCHERS, {"lever": agg}),
                patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://discord.test/hook"}),
                patch("job_monitor.send_discord_notification") as notify,
                patch("job_monitor.time.sleep"),
            ):
                job_monitor.main()
                notify.assert_not_called()
                agg.return_value = agg.return_value + [
                    ("j2", "Backend Software Engineer", "https://agg.test/j2", "Remote - US", "", "", "Acme")
                ]
                job_monitor.main()
            sent = [job[0] for job in notify.call_args.args[2]]
        self.assertEqual(sent, ["Backend Software Engineer @ Acme"])

    def test_require_early_career_source_option(self):
        source = {
            "keyword_categories": {"SWE": {"title": ["software engineer"]}},
            "early_career_keywords": ["new grad", "engineer i"],
            "require_early_career": True,
        }
        threshold = score.DEFAULT_SCORE_THRESHOLD
        unstated, result, _ = job_monitor.evaluate_job(
            source, {}, threshold, "Software Engineer", "Remote - US", "", "Build APIs."
        )
        new_grad, _, _ = job_monitor.evaluate_job(
            source, {}, threshold, "Software Engineer, New Grad", "Remote - US", "", "Build APIs."
        )
        entry_level_body, _, _ = job_monitor.evaluate_job(
            source, {}, threshold, "Software Engineer", "Remote - US", "", "An entry-level role."
        )
        self.assertFalse(unstated)
        self.assertIn("no early-career signal (required by source)", result["failed"])
        self.assertTrue(new_grad)
        self.assertTrue(entry_level_body)

    def test_posting_keys_expire(self):
        from datetime import date as real_date

        state = {job_monitor.POSTING_KEYS_STATE_KEY: {"a|b": "2026-01-01", "c|d": "2026-11-01"}}
        keys = job_monitor._load_posting_keys(state, real_date(2026, 11, 17))
        self.assertEqual(keys, {"c|d": "2026-11-01"})
        self.assertEqual(job_monitor.posting_key("Acme, Inc.", "Software Engineer (NYC)"), "acme|software engineer nyc")

    def test_body_only_category_matches_are_not_an_eligibility_signal(self):
        # Reverses 8ae1266: oracle evaluation showed description-only matches
        # letting sales and operations roles through. The role must be in the
        # title or team/department.
        source = {
            "keyword_categories": {
                "DevOps": {
                    "title": ["kubernetes"],
                    "context": ["devops"],
                },
                "AWS/Cloud": {
                    "title": ["aws"],
                    "context": ["cloud engineering"],
                },
            },
            "early_career_keywords": ["junior", "entry level"],
            "exclude_keywords": ["senior"],
        }

        result = score.score_job(
            "Account Executive",
            "Remote",
            "Sales",
            "Sell services built on AWS and Kubernetes with CI/CD automation.",
            source,
            {},
            location_matches=True,
        )

        self.assertEqual(result["categories"], ["DevOps", "AWS/Cloud"])
        self.assertFalse(result["strong_category_match"])
        self.assertFalse(job_monitor._has_eligibility_signal(result))

    def test_level_and_location_alone_do_not_pass(self):
        # The open scoring bug: right level + right location used to reach the
        # threshold with no skill fit (25 + 20 = 45).
        source = {
            "keyword_categories": {
                "Data Analytics": {"title": ["data analyst"], "context": ["analytics"]},
            },
            "early_career_keywords": ["junior", "entry level"],
            "exclude_keywords": ["senior"],
        }
        profile = {"skills": {"data_analytics": ["analytics"]}}
        threshold = score.DEFAULT_SCORE_THRESHOLD
        notified, result, _ = job_monitor.evaluate_job(
            source,
            profile,
            threshold,
            "Junior Marketing Coordinator",
            "New York, NY",
            "Marketing",
            "0-2 years of experience. You will report on campaign analytics.",
        )
        self.assertFalse(notified)
        self.assertLess(result["score"], threshold)

    def test_role_in_title_with_junior_signal_passes(self):
        source = {
            "keyword_categories": {
                "Software Engineering": {"title": ["software engineer"], "context": []},
            },
            "early_career_keywords": ["junior", "engineer i"],
            "exclude_keywords": ["senior", "engineer ii"],
        }
        notified, result, _ = job_monitor.evaluate_job(
            source, {}, score.DEFAULT_SCORE_THRESHOLD,
            "Software Engineer I", "New York, NY", "", "Build backend services in Python.",
        )
        self.assertTrue(notified)
        self.assertIn("early-career", result["matched"])

    def test_years_of_experience_gate(self):
        self.assertEqual(score.required_years("3+ years of experience with Python"), 3)
        self.assertEqual(score.required_years("1-3 years of experience"), 1)
        self.assertEqual(score.required_years("minimum of 4 years of professional experience"), 4)
        self.assertEqual(score.required_years("5 plus years working in SaaS"), 5)
        self.assertIsNone(score.required_years("4 years of experience in lieu of a degree"))
        self.assertIsNone(score.required_years("401(k) vesting after 3 years"))
        self.assertIsNone(score.required_years("We have grown 10 years in a row"))

        source = {"keyword_categories": {"SWE": {"title": ["software engineer"]}}}
        result = score.score_job(
            "Software Engineer", "New York, NY", "", "Requires 3+ years of experience.",
            source, {}, location_matches=True,
        )
        self.assertTrue(result["veto"])
        relaxed = score.score_job(
            "Software Engineer", "New York, NY", "", "Requires 3+ years of experience.",
            source, {"preferences": {"max_years_experience": 4}}, location_matches=True,
        )
        self.assertFalse(relaxed["veto"])

    def test_non_role_titles_are_vetoed(self):
        source = {
            "keyword_categories": {"SWE": {"title": ["software engineer"]}},
            "non_role_title_keywords": ["general application", "talent community"],
        }
        result = score.score_job(
            "Software Engineer - Talent Community", "Remote", "", "", source, {},
        )
        self.assertTrue(result["veto"])
        self.assertEqual(result["summary"], "veto: not a specific role")

    def test_nyc_among_other_cities_is_local(self):
        location_filter = {
            "include": ["New York", "NYC", "Manhattan", "Brooklyn"],
            "include_remote": True,
            "remote_include": ["United States", "USA", "US"],
            "allow_unknown": False,
        }
        self.assertTrue(
            job_monitor.matches_location("Palo Alto, CA / NYC / SF / Seattle", location_filter)
        )
        self.assertFalse(job_monitor.matches_location("Brooklyn Park, MN", location_filter))
        self.assertFalse(
            job_monitor.matches_location("Seattle, WA / Manhattan, KS", location_filter)
        )

    def test_canadian_remote_locations_are_not_us_remote(self):
        location_filter = {
            "include": ["New York"],
            "include_remote": True,
            "remote_include": ["United States", "USA", "US"],
            "allow_unspecified_remote": True,
            "allow_unknown": False,
        }
        self.assertFalse(job_monitor.matches_location("Mississauga, remote", location_filter))
        self.assertTrue(job_monitor.matches_location("Remote - US", location_filter))


if __name__ == "__main__":
    unittest.main()
