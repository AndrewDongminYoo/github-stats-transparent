import asyncio
import subprocess
import sys
import types
import unittest
from unittest import mock

sys.modules.setdefault(
    "aiohttp",
    types.SimpleNamespace(
        ClientError=Exception,
        ClientSession=object,
    ),
)
sys.modules.setdefault(
    "requests",
    types.SimpleNamespace(
        get=lambda *args, **kwargs: None,
        post=lambda *args, **kwargs: None,
    ),
)

from github_stats import Stats  # noqa: E402


class _FakeResponse:
    def __init__(self, status: int):
        self.status = status


class _FakeSession:
    async def get(self, *args, **kwargs):
        return _FakeResponse(202)


class _FakeQueries:
    def __init__(self, responses=None):
        self.access_token = "token"
        self.semaphore = asyncio.Semaphore(10)
        self.session = _FakeSession()
        self._responses = responses or {}

    async def query_rest(self, path, params=None):
        responses = self._responses.get(path, [])
        if responses:
            value = responses.pop(0)
            if isinstance(value, tuple):
                return value[1]
            return value
        return {}

    async def query_rest_response(
        self,
        path,
        params=None,
        max_attempts=10,
        retry_statuses=None,
        verbose=True,
    ):
        responses = self._responses.get(path, [])
        if responses:
            value = responses.pop(0)
            if isinstance(value, tuple):
                return value
            return 200, value
        return 200, {}


async def _run_immediately(func, *args, **kwargs):
    return func(*args, **kwargs)


class StatsTests(unittest.IsolatedAsyncioTestCase):
    async def test_repository_stats_fetch_smaller_pages_until_exhausted(self):
        stats = Stats("octocat", "token", None)

        def page(name, stars, cursor, has_next_page):
            return {
                "data": {
                    "viewer": {
                        "login": "octocat",
                        "name": "Octocat",
                        "repositories": {
                            "pageInfo": {
                                "endCursor": cursor,
                                "hasNextPage": has_next_page,
                            },
                            "nodes": [
                                {
                                    "nameWithOwner": name,
                                    "stargazers": {"totalCount": stars},
                                    "forkCount": 0,
                                    "languages": {"edges": []},
                                }
                            ],
                        },
                        "repositoriesContributedTo": {
                            "pageInfo": {"endCursor": None, "hasNextPage": False},
                            "nodes": [],
                        },
                    }
                }
            }

        pages = [
            page("octocat/first", 3, "next-owned", True),
            page("octocat/second", 5, "last-owned", False),
        ]
        with mock.patch.object(stats.queries, "query", side_effect=pages) as query:
            self.assertEqual(await stats.stargazers, 8)
            self.assertEqual(await stats.repos, {"octocat/first", "octocat/second"})

        first_query, second_query = [call.args[0] for call in query.await_args_list]
        self.assertEqual(first_query.count("first: 25"), 2)
        self.assertEqual(second_query.count("first: 25"), 2)
        self.assertIn('after: "next-owned"', second_query)

    async def test_fetch_lines_changed_uses_cached_login_when_username_missing(self):
        stats = Stats(None, "token", None)
        stats._login = "octocat"
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/repo/stats/contributors": [
                    (
                        200,
                        [
                            {
                                "author": {"login": "octocat"},
                                "weeks": [{"a": 5, "d": 2}],
                            }
                        ],
                    )
                ],
            }
        )

        result = await stats._fetch_lines_changed("owner/repo")

        self.assertEqual(result, (5, 2, "api"))

    async def test_fetch_lines_changed_treats_no_content_as_zero_api_success(self):
        stats = Stats("octocat", "token", None)
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/repo/stats/contributors": [(204, {})],
            }
        )

        result = await stats._fetch_lines_changed("owner/repo")

        self.assertEqual(result, (0, 0, "api"))

    async def test_lines_changed_falls_back_to_git_when_stats_api_never_finishes(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/repo/stats/contributors": [(202, {})] * 10,
            }
        )
        stats._get_lines_changed_from_git = mock.AsyncMock(
            return_value=(7, 3, "git_fallback")
        )

        with mock.patch("github_stats.asyncio.sleep", new=mock.AsyncMock()):
            result = await stats.lines_changed

        self.assertEqual(result, (7, 3))
        stats._get_lines_changed_from_git.assert_awaited_once_with("owner/repo")

    async def test_lines_changed_summary_counts_api_fallback_and_failures(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/api", "owner/fallback", "owner/fail"}
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/api/stats/contributors": [
                    (
                        200,
                        [
                            {
                                "author": {"login": "octocat"},
                                "weeks": [{"a": 4, "d": 1}],
                            }
                        ],
                    )
                ],
                "/repos/owner/fallback/stats/contributors": [(202, {})] * 10,
                "/repos/owner/fail/stats/contributors": [(500, {"message": "boom"})],
            }
        )
        stats._get_lines_changed_from_git = mock.AsyncMock(
            return_value=(3, 2, "git_fallback")
        )

        with mock.patch("github_stats.asyncio.sleep", new=mock.AsyncMock()):
            result = await stats.lines_changed
            summary = await stats.lines_changed_summary

        self.assertEqual(result, (7, 3))
        self.assertEqual(
            summary,
            {
                "api_success": 1,
                "git_fallback_success": 1,
                "failed": 1,
                "git_unavailable": 0,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 1,
            },
        )

    async def test_lines_changed_summary_treats_no_content_as_api_success(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/repo/stats/contributors": [(204, {})],
            }
        )

        result = await stats.lines_changed
        summary = await stats.lines_changed_summary

        self.assertEqual(result, (0, 0))
        self.assertEqual(
            summary,
            {
                "api_success": 1,
                "git_fallback_success": 0,
                "failed": 0,
                "git_unavailable": 0,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 0,
            },
        )

    async def test_lines_changed_summary_redacts_repository_names(self):
        stats = Stats("octocat", "token", None)
        stats._lines_changed = (7, 3)
        stats._lines_changed_summary = {
            "api_success": 2,
            "git_fallback_success": 1,
            "failed": 1,
            "git_unavailable": 0,
            "clone_failed": 1,
            "git_log_failed": 0,
            "other_api_error": 0,
        }

        summary = await stats.lines_changed_summary_text

        self.assertEqual(
            summary,
            "Lines changed sources: API 2 | git fallback 1 | failed 1",
        )
        self.assertNotIn("owner/api", summary)
        self.assertNotIn("owner/fallback", summary)

    async def test_lines_changed_failure_summary_text_only_reports_nonzero_causes(self):
        stats = Stats("octocat", "token", None)
        stats._lines_changed_summary = {
            "api_success": 1,
            "git_fallback_success": 0,
            "failed": 3,
            "git_unavailable": 1,
            "clone_failed": 1,
            "git_log_failed": 0,
            "other_api_error": 1,
        }

        failure_summary = await stats.lines_changed_failure_summary_text

        self.assertEqual(
            failure_summary,
            "Lines changed failure causes: "
            "git unavailable 1 | clone failed 1 | other/api error 1",
        )

    async def test_lines_changed_summary_recovers_from_missing_summary_cache(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats._lines_changed = (99, 99)
        stats._lines_changed_summary = None
        stats._fetch_lines_changed = mock.AsyncMock(return_value=(2, 1, "api"))

        summary = await stats.lines_changed_summary

        self.assertEqual(
            summary,
            {
                "api_success": 1,
                "git_fallback_success": 0,
                "failed": 0,
                "git_unavailable": 0,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 0,
            },
        )
        self.assertEqual(stats._lines_changed, (2, 1))
        stats._fetch_lines_changed.assert_awaited_once_with("owner/repo")

    async def test_recompute_lines_changed_cache_replaces_stale_values(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats._lines_changed = (99, 99)
        stats._lines_changed_summary = {
            "api_success": 0,
            "git_fallback_success": 0,
            "failed": 1,
            "git_unavailable": 1,
            "clone_failed": 0,
            "git_log_failed": 0,
            "other_api_error": 0,
        }
        stats._fetch_lines_changed = mock.AsyncMock(return_value=(4, 2, "api"))

        await stats._recompute_lines_changed_cache()

        self.assertEqual(stats._lines_changed, (4, 2))
        self.assertEqual(
            stats._lines_changed_summary,
            {
                "api_success": 1,
                "git_fallback_success": 0,
                "failed": 0,
                "git_unavailable": 0,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 0,
            },
        )
        stats._fetch_lines_changed.assert_awaited_once_with("owner/repo")

    async def test_lines_changed_result_is_reused_after_first_calculation(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats._fetch_lines_changed = mock.AsyncMock(return_value=(1, 1, "api"))

        first = await stats.lines_changed
        summary = await stats.lines_changed_summary
        second = await stats.lines_changed

        self.assertEqual(first, (1, 1))
        self.assertEqual(
            summary,
            {
                "api_success": 1,
                "git_fallback_success": 0,
                "failed": 0,
                "git_unavailable": 0,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 0,
            },
        )
        self.assertEqual(second, (1, 1))
        stats._fetch_lines_changed.assert_awaited_once_with("owner/repo")

    async def test_get_user_emails_falls_back_to_noreply_address(self):
        stats = Stats("octocat", "token", None)
        stats.queries = _FakeQueries(
            responses={
                "/user/emails": [(403, {"message": "Forbidden"})],
            }
        )

        result = await stats._get_user_emails()

        self.assertEqual(result, ["octocat@users.noreply.github.com"])

    async def test_git_fallback_sums_numstat_for_all_known_emails(self):
        stats = Stats("octocat", "token", None)

        with mock.patch.object(
            stats,
            "_get_user_emails",
            new=mock.AsyncMock(return_value=["one@example.com", "two@example.com"]),
        ), mock.patch(
            "github_stats.shutil.which", return_value="/usr/bin/git"
        ), mock.patch(
            "github_stats.asyncio.to_thread", side_effect=_run_immediately
        ), mock.patch(
            "github_stats.subprocess.run"
        ) as run_mock:
            run_mock.side_effect = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout="5\t3\tfoo.py\n-\t4\tbin.dat\n2\t1\tbar.py\n",
                    stderr="",
                ),
            ]

            result = await stats._get_lines_changed_from_git("owner/repo")

        self.assertEqual(result, (7, 8, "git_fallback"))
        log_command = run_mock.call_args_list[1].args[0]
        self.assertEqual(log_command[:4], ["git", "-C", log_command[2], "log"])
        self.assertEqual(log_command.count("--author"), 2)
        self.assertIn("one@example.com", log_command)
        self.assertIn("two@example.com", log_command)

    async def test_git_fallback_uses_cached_login_when_username_missing(self):
        stats = Stats(None, "token", None)
        stats._login = "octocat"

        with mock.patch.object(
            stats,
            "_get_user_emails",
            new=mock.AsyncMock(return_value=["one@example.com"]),
        ), mock.patch(
            "github_stats.shutil.which", return_value="/usr/bin/git"
        ), mock.patch(
            "github_stats.asyncio.to_thread", side_effect=_run_immediately
        ), mock.patch(
            "github_stats.subprocess.run"
        ) as run_mock:
            run_mock.side_effect = [
                subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=[],
                    returncode=0,
                    stdout="1\t1\tfoo.py\n",
                    stderr="",
                ),
            ]

            result = await stats._get_lines_changed_from_git("owner/repo")

        self.assertEqual(result, (1, 1, "git_fallback"))
        clone_command = run_mock.call_args_list[0].args[0]
        # trunk-ignore(trufflehog/URI): Synthetic userinfo fixture verifies cached-login fallback.
        self.assertIn("https://octocat:token@github.com/owner/repo.git", clone_command)

    async def test_git_fallback_returns_failed_when_git_is_unavailable(self):
        stats = Stats("octocat", "token", None)

        with mock.patch("github_stats.shutil.which", return_value=None):
            result = await stats._get_lines_changed_from_git("owner/repo")

        self.assertEqual(result, (0, 0, "git_unavailable"))

    async def test_lines_changed_summary_counts_failed_git_fallback(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/repo/stats/contributors": [(202, {})] * 10,
            }
        )
        stats._get_lines_changed_from_git = mock.AsyncMock(
            return_value=(0, 0, "failed")
        )

        with mock.patch("github_stats.asyncio.sleep", new=mock.AsyncMock()):
            result = await stats.lines_changed
            summary = await stats.lines_changed_summary

        self.assertEqual(result, (0, 0))
        self.assertEqual(
            summary,
            {
                "api_success": 0,
                "git_fallback_success": 0,
                "failed": 1,
                "git_unavailable": 0,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 1,
            },
        )

    async def test_lines_changed_summary_counts_failed_git_unavailable(self):
        stats = Stats("octocat", "token", None)
        stats._repos = {"owner/repo"}
        stats.queries = _FakeQueries(
            responses={
                "/repos/owner/repo/stats/contributors": [(202, {})] * 10,
            }
        )
        stats._get_lines_changed_from_git = mock.AsyncMock(
            return_value=(0, 0, "git_unavailable")
        )

        with mock.patch("github_stats.asyncio.sleep", new=mock.AsyncMock()):
            summary = await stats.lines_changed_summary

        self.assertEqual(
            summary,
            {
                "api_success": 0,
                "git_fallback_success": 0,
                "failed": 1,
                "git_unavailable": 1,
                "clone_failed": 0,
                "git_log_failed": 0,
                "other_api_error": 0,
            },
        )


if __name__ == "__main__":
    unittest.main()
