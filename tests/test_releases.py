"""Tests for the release management domain and HTTP API.

Run with: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer

import releases
import server


TODAY = date(2026, 1, 15)


def future(days: int = 30) -> str:
    return (TODAY + timedelta(days=days)).isoformat()


class ReleaseValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = releases.Workspace(today=TODAY)

    def test_status_defaults_to_draft(self) -> None:
        release = self.ws.create_release("Holiday release", None, future())
        self.assertEqual(release["status"], "Draft")

    def test_name_is_required(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("   ", "Draft", future())
        self.assertEqual(ctx.exception.field, "name")

    def test_name_length_is_capped(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("x" * (releases.NAME_LIMIT + 1), "Draft",
                                   future())
        self.assertEqual(ctx.exception.field, "name")

    def test_status_must_be_known(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("Release", "Deprecated", future())
        self.assertEqual(ctx.exception.field, "status")

    def test_target_date_is_required(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("Release", "Active", "")
        self.assertEqual(ctx.exception.field, "target_date")

    def test_target_date_must_parse(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("Release", "Active", "15/01/2026")
        self.assertEqual(ctx.exception.field, "target_date")

    def test_target_date_cannot_be_in_the_past(self) -> None:
        yesterday = (TODAY - timedelta(days=1)).isoformat()
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("Release", "Active", yesterday)
        self.assertEqual(ctx.exception.field, "target_date")
        self.assertIn("today or later", str(ctx.exception))

    def test_target_date_today_is_allowed(self) -> None:
        release = self.ws.create_release("Release", "Active", TODAY.isoformat())
        self.assertEqual(release["target_date"], TODAY.isoformat())

    def test_duplicate_names_are_rejected_case_insensitively(self) -> None:
        self.ws.create_release("Autumn release", "Draft", future())
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.create_release("autumn RELEASE", "Draft", future())
        self.assertEqual(ctx.exception.field, "name")

    def test_created_release_appears_in_the_list(self) -> None:
        before = len(self.ws.list_releases())
        self.ws.create_release("New release", "Shipped", future())
        self.assertEqual(len(self.ws.list_releases()), before + 1)

    def test_dates_are_formatted_for_the_table(self) -> None:
        release = self.ws.create_release("Dated", "Draft", "2026-02-03")
        self.assertEqual(release["target_date_label"], "03 Feb 2026")


class SprintAssociationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = releases.Workspace(today=TODAY)
        self.release = self.ws.create_release("Sprint release", "Draft", future())

    def test_release_can_be_created_without_sprints(self) -> None:
        detail = self.ws.get_release(self.release["id"])
        self.assertEqual(detail["sprints"], [])
        self.assertEqual(detail["sprint_count"], 0)

    def test_add_sprint_updates_counts(self) -> None:
        detail = self.ws.add_sprint(self.release["id"], "sprint-23")
        self.assertEqual(detail["sprint_count"], 1)
        self.assertEqual(detail["user_story_count"], 2)
        self.assertEqual(detail["closed_user_story_count"], 1)

    def test_sprint_cannot_be_added_twice(self) -> None:
        self.ws.add_sprint(self.release["id"], "sprint-23")
        with self.assertRaises(releases.ReleaseError):
            self.ws.add_sprint(self.release["id"], "sprint-23")

    def test_sprint_cannot_be_shared_between_releases(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.add_sprint(self.release["id"], "sprint-18")
        self.assertIn("already linked", str(ctx.exception))

    def test_unknown_sprint_is_rejected(self) -> None:
        with self.assertRaises(releases.NotFoundError):
            self.ws.add_sprint(self.release["id"], "sprint-missing")

    def test_remove_sprint_delinks_it(self) -> None:
        self.ws.add_sprint(self.release["id"], "sprint-23")
        detail = self.ws.remove_sprint(self.release["id"], "sprint-23")
        self.assertEqual(detail["sprint_count"], 0)
        sprint = next(
            item for item in self.ws.list_sprints() if item["id"] == "sprint-23"
        )
        self.assertIsNone(sprint["release_id"])

    def test_removing_a_sprint_that_is_not_linked_fails(self) -> None:
        with self.assertRaises(releases.NotFoundError):
            self.ws.remove_sprint(self.release["id"], "sprint-23")


class DeleteReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = releases.Workspace(today=TODAY)
        self.release = self.ws.create_release("Delete me", "Draft", future())
        self.ws.add_sprint(self.release["id"], "sprint-23")

    def test_delete_unlinks_sprints_and_stories(self) -> None:
        result = self.ws.delete_release(self.release["id"])
        self.assertEqual(result["delinked_sprints"], 1)
        self.assertEqual(result["delinked_user_stories"], 2)
        sprint = next(
            item for item in self.ws.list_sprints() if item["id"] == "sprint-23"
        )
        self.assertIsNone(sprint["release_id"])

    def test_deleted_release_is_gone(self) -> None:
        self.ws.delete_release(self.release["id"])
        with self.assertRaises(releases.NotFoundError):
            self.ws.get_release(self.release["id"])

    def test_deleting_unknown_release_fails(self) -> None:
        with self.assertRaises(releases.NotFoundError):
            self.ws.delete_release("nope")


class ReleaseNotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = releases.Workspace(today=TODAY)
        self.release = self.ws.create_release("Notes release", "Active",
                                              future())

    def test_notes_require_a_sprint(self) -> None:
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.generate_notes(self.release["id"])
        self.assertEqual(ctx.exception.field, "sprints")

    def test_notes_require_closed_user_stories(self) -> None:
        self.ws.add_sprint(self.release["id"], "sprint-24")
        with self.assertRaises(releases.ReleaseError) as ctx:
            self.ws.generate_notes(self.release["id"])
        self.assertEqual(ctx.exception.field, "user_stories")

    def test_notes_include_only_closed_stories(self) -> None:
        self.ws.add_sprint(self.release["id"], "sprint-23")
        result = self.ws.generate_notes(self.release["id"])
        self.assertIn("Notes release", result["notes"])
        self.assertIn("ISY-151 Retry failed payment webhooks", result["notes"])
        self.assertNotIn("Show payment audit trail", result["notes"])
        self.assertEqual(result["sprint_count"], 1)
        self.assertEqual(result["user_story_count"], 1)

    def test_notes_follow_sprint_removal(self) -> None:
        self.ws.add_sprint(self.release["id"], "sprint-23")
        self.ws.remove_sprint(self.release["id"], "sprint-23")
        with self.assertRaises(releases.ReleaseError):
            self.ws.generate_notes(self.release["id"])


class PermissionTests(unittest.TestCase):
    def test_po_and_admin_can_manage(self) -> None:
        for role in ("po", "admin", "workspace_admin", "PO"):
            self.assertTrue(releases.can_manage(role), role)

    def test_viewer_cannot_manage(self) -> None:
        for role in ("viewer", "", None, "something-else"):
            self.assertFalse(releases.can_manage(role), role)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.thread = threading.Thread(
            target=cls.httpd.serve_forever, daemon=True
        )
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def request(self, method, path, body=None, role=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if role:
            req.add_header("X-ISycle-Role", role)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def json_request(self, method, path, body=None, role=None):
        status, _, raw = self.request(method, path, body, role)
        return status, json.loads(raw or b"{}")

    def create_release(self, name):
        status, data = self.json_request(
            "POST",
            "/api/releases",
            {
                "name": name,
                "status": "Draft",
                "target_date": (date.today() + timedelta(days=30)).isoformat(),
            },
            role="po",
        )
        self.assertEqual(status, 201, data)
        return data

    def test_list_releases_returns_seeded_items(self) -> None:
        status, data = self.json_request("GET", "/api/releases")
        self.assertEqual(status, 200)
        names = [item["name"] for item in data["items"]]
        self.assertIn("Release name lorem ipsum", names)
        self.assertTrue(data["can_manage"])

    def test_release_page_is_served(self) -> None:
        status, headers, raw = self.request("GET", "/releases")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"Release management", raw)

    def test_static_assets_are_served(self) -> None:
        for path, content_type in (
            ("/releases.css", "text/css"),
            ("/releases.js", "application/javascript"),
            ("/assets/deloitte-logo.png", "image/png"),
        ):
            status, headers, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(content_type, headers["Content-Type"])

    def test_viewer_cannot_create_or_delete(self) -> None:
        status, data = self.json_request(
            "POST",
            "/api/releases",
            {"name": "Viewer release", "status": "Draft",
             "target_date": future()},
            role="viewer",
        )
        self.assertEqual(status, 403)
        self.assertIn("PO or workspace admin", data["error"])

        release = self.create_release("Protected release")
        status, _ = self.json_request(
            "DELETE", f"/api/releases/{release['id']}", role="viewer"
        )
        self.assertEqual(status, 403)

    def test_create_then_delete_round_trip(self) -> None:
        release = self.create_release("API round trip")
        self.assertEqual(release["status"], "Draft")
        status, detail = self.json_request(
            "GET", f"/api/releases/{release['id']}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(detail["name"], "API round trip")

        status, deleted = self.json_request(
            "DELETE", f"/api/releases/{release['id']}", role="admin"
        )
        self.assertEqual(status, 200)
        self.assertEqual(deleted["delinked_sprints"], 0)

        status, _ = self.json_request("GET", f"/api/releases/{release['id']}")
        self.assertEqual(status, 404)

    def test_invalid_target_date_returns_field_error(self) -> None:
        status, data = self.json_request(
            "POST",
            "/api/releases",
            {"name": "Past release", "status": "Draft",
             "target_date": "2020-01-01"},
            role="po",
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["field"], "target_date")
        self.assertIn("today or later", data["error"])

    def test_notes_endpoint_reports_missing_sprints(self) -> None:
        release = self.create_release("Notes without sprint")
        status, data = self.json_request(
            "GET", f"/api/releases/{release['id']}/notes"
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["field"], "sprints")

    def test_sprint_can_be_added_and_removed(self) -> None:
        release = self.create_release("Sprint flow")
        status, detail = self.json_request(
            "POST",
            f"/api/releases/{release['id']}/sprints",
            {"sprint_id": "sprint-24"},
            role="po",
        )
        self.assertEqual(status, 200, detail)
        self.assertEqual(detail["sprint_count"], 1)

        status, _ = self.json_request(
            "GET", f"/api/releases/{release['id']}/notes"
        )
        self.assertEqual(status, 400)

        status, detail = self.json_request(
            "DELETE",
            f"/api/releases/{release['id']}/sprints/sprint-24",
            role="po",
        )
        self.assertEqual(status, 200)
        self.assertEqual(detail["sprint_count"], 0)


if __name__ == "__main__":
    unittest.main()
