"""Release management for an ISycle workspace.

A release groups sprints. Release notes are built from the user stories inside
those sprints that are in the closed state. A release may exist without any
sprint, but it cannot produce release notes until it has sprints with closed
user stories.

State is kept in memory, like the rest of the bridge. Standard library only.
"""

from __future__ import annotations

import threading
import uuid
from datetime import date, datetime
from typing import Any, Callable

STATUSES = ("Draft", "Active", "Shipped")
# "Deprecated" only appears on records created before this workflow existed.
MANAGE_ROLES = frozenset({"po", "admin", "workspace_admin"})
CLOSED_STATE = "closed"
NAME_LIMIT = 120

Today = date | Callable[[], date] | None


class ReleaseError(ValueError):
    """A request that cannot be satisfied. ``field`` drives form errors."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class NotFoundError(LookupError):
    pass


class ForbiddenError(PermissionError):
    pass


def can_manage(role: str | None) -> bool:
    return (role or "").strip().lower() in MANAGE_ROLES


def format_date(iso_date: str) -> str:
    return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%d %b %Y")


def _clean_name(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        raise ReleaseError("Release name is required.", "name")
    if len(name) > NAME_LIMIT:
        raise ReleaseError(
            f"Release name must be {NAME_LIMIT} characters or fewer.", "name"
        )
    return name


def _clean_status(value: Any) -> str:
    status = str(value or "").strip() or "Draft"
    if status not in STATUSES:
        raise ReleaseError(
            "Status must be one of Draft, Active or Shipped.", "status"
        )
    return status


def _clean_target_date(value: Any, today: date) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ReleaseError("Target date is required.", "target_date")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        raise ReleaseError(
            "Enter a valid target date (YYYY-MM-DD).", "target_date"
        ) from None
    if parsed < today:
        raise ReleaseError(
            "Target date must be today or later.", "target_date"
        )
    return parsed.isoformat()


class Workspace:
    """In-memory workspace with releases, sprints and user stories."""

    def __init__(self, today: Today = None) -> None:
        self._lock = threading.RLock()
        self._releases: dict[str, dict] = {}
        self._sprints: dict[str, dict] = {}
        self._today = today
        self._seed()

    # -- internals ---------------------------------------------------------

    def _now(self) -> date:
        if callable(self._today):
            return self._today()
        return self._today or date.today()

    def _release(self, release_id: str) -> dict:
        release = self._releases.get(release_id)
        if release is None:
            raise NotFoundError("Release not found.")
        return release

    def _sprint(self, sprint_id: str) -> dict:
        sprint = self._sprints.get(sprint_id)
        if sprint is None:
            raise NotFoundError("Sprint not found.")
        return sprint

    def _stories_for(self, release: dict) -> list[dict]:
        stories: list[dict] = []
        for sprint_id in release["sprint_ids"]:
            sprint = self._sprints.get(sprint_id)
            if sprint is None:
                continue
            for story in sprint["user_stories"]:
                stories.append({**story, "sprint_id": sprint["id"],
                                "sprint_name": sprint["name"]})
        return stories

    def _summary(self, release: dict) -> dict:
        stories = self._stories_for(release)
        return {
            "id": release["id"],
            "name": release["name"],
            "status": release["status"],
            "target_date": release["target_date"],
            "target_date_label": format_date(release["target_date"]),
            "note": release.get("note"),
            "sprint_count": len(release["sprint_ids"]),
            "user_story_count": len(stories),
            "closed_user_story_count": sum(
                1 for story in stories if story["state"] == CLOSED_STATE
            ),
        }

    def _detail(self, release: dict) -> dict:
        detail = self._summary(release)
        sprints = []
        for sprint_id in release["sprint_ids"]:
            sprint = self._sprints.get(sprint_id)
            if sprint is None:
                continue
            closed = sum(
                1 for story in sprint["user_stories"]
                if story["state"] == CLOSED_STATE
            )
            sprints.append({
                "id": sprint["id"],
                "name": sprint["name"],
                "user_story_count": len(sprint["user_stories"]),
                "closed_user_story_count": closed,
            })
        detail["sprints"] = sprints
        detail["user_stories"] = self._stories_for(release)
        return detail

    # -- reads -------------------------------------------------------------

    def list_releases(self) -> list[dict]:
        with self._lock:
            return [self._summary(release) for release in self._releases.values()]

    def get_release(self, release_id: str) -> dict:
        with self._lock:
            return self._detail(self._release(release_id))

    def list_sprints(self) -> list[dict]:
        with self._lock:
            items = []
            for sprint in self._sprints.values():
                release = self._releases.get(sprint["release_id"] or "")
                items.append({
                    "id": sprint["id"],
                    "name": sprint["name"],
                    "release_id": sprint["release_id"],
                    "release_name": release["name"] if release else None,
                    "user_story_count": len(sprint["user_stories"]),
                    "closed_user_story_count": sum(
                        1 for story in sprint["user_stories"]
                        if story["state"] == CLOSED_STATE
                    ),
                })
            return items

    # -- writes ------------------------------------------------------------

    def create_release(
        self, name: Any, status: Any = None, target_date: Any = None
    ) -> dict:
        clean_name = _clean_name(name)
        clean_status = _clean_status(status)
        clean_date = _clean_target_date(target_date, self._now())
        with self._lock:
            if any(
                release["name"].casefold() == clean_name.casefold()
                for release in self._releases.values()
            ):
                raise ReleaseError(
                    "A release with this name already exists.", "name"
                )
            release = {
                "id": uuid.uuid4().hex[:12],
                "name": clean_name,
                "status": clean_status,
                "target_date": clean_date,
                "note": None,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "sprint_ids": [],
            }
            self._releases[release["id"]] = release
            return self._detail(release)

    def delete_release(self, release_id: str) -> dict:
        with self._lock:
            release = self._release(release_id)
            delinked_sprints = 0
            for sprint_id in release["sprint_ids"]:
                sprint = self._sprints.get(sprint_id)
                if sprint is not None and sprint["release_id"] == release_id:
                    sprint["release_id"] = None
                    delinked_sprints += 1
            delinked_stories = len(self._stories_for(release))
            del self._releases[release_id]
            return {
                "id": release_id,
                "name": release["name"],
                "delinked_sprints": delinked_sprints,
                "delinked_user_stories": delinked_stories,
            }

    def add_sprint(self, release_id: str, sprint_id: Any) -> dict:
        sprint_key = str(sprint_id or "").strip()
        if not sprint_key:
            raise ReleaseError("Choose a sprint to add.", "sprint_id")
        with self._lock:
            release = self._release(release_id)
            sprint = self._sprint(sprint_key)
            if sprint["release_id"] == release_id:
                raise ReleaseError("This sprint is already in the release.",
                                   "sprint_id")
            if sprint["release_id"]:
                other = self._releases.get(sprint["release_id"])
                name = other["name"] if other else "another release"
                raise ReleaseError(
                    f'This sprint is already linked to "{name}".', "sprint_id"
                )
            sprint["release_id"] = release_id
            release["sprint_ids"].append(sprint_key)
            return self._detail(release)

    def remove_sprint(self, release_id: str, sprint_id: str) -> dict:
        with self._lock:
            release = self._release(release_id)
            sprint = self._sprint(sprint_id)
            if sprint_id not in release["sprint_ids"]:
                raise NotFoundError("This sprint is not part of the release.")
            release["sprint_ids"].remove(sprint_id)
            sprint["release_id"] = None
            return self._detail(release)

    def generate_notes(self, release_id: str) -> dict:
        with self._lock:
            release = self._release(release_id)
            sprints = [
                self._sprints[sprint_id] for sprint_id in release["sprint_ids"]
                if sprint_id in self._sprints
            ]
            if not sprints:
                raise ReleaseError(
                    "Add at least one sprint to this release before generating "
                    "release notes.",
                    "sprints",
                )
            lines = [
                f"# Release notes — {release['name']}",
                f"Status: {release['status']}",
                f"Target date: {format_date(release['target_date'])}",
            ]
            total = 0
            for sprint in sprints:
                closed = [
                    story for story in sprint["user_stories"]
                    if story["state"] == CLOSED_STATE
                ]
                if not closed:
                    continue
                lines.append("")
                lines.append(f"## {sprint['name']}")
                for story in closed:
                    lines.append(f"- {story['id']} {story['title']}")
                total += len(closed)
            if total == 0:
                raise ReleaseError(
                    "This release has no closed user stories yet. Close user "
                    "stories in its sprints to generate release notes.",
                    "user_stories",
                )
            return {
                "notes": "\n".join(lines),
                "sprint_count": len(sprints),
                "user_story_count": total,
            }

    # -- seed --------------------------------------------------------------

    def _seed(self) -> None:
        """Seed the workspace with the releases and sprints in the design."""
        sprints = [
            ("sprint-18", "Sprint 18 - Checkout", [
                ("ISY-101", "Express checkout for returning users", CLOSED_STATE),
            ]),
            ("sprint-19", "Sprint 19 - Feature rollout", [
                ("ISY-112", "Feature flag targeting by workspace", CLOSED_STATE),
                ("ISY-118", "Rollout guardrails and kill switch", CLOSED_STATE),
            ]),
            ("sprint-20", "Sprint 20 - Bug fixes", [
                ("ISY-124", "Fix duplicate sprint totals", CLOSED_STATE),
            ]),
            ("sprint-21", "Sprint 21 - UI redesign", [
                ("ISY-131", "New release table layout", CLOSED_STATE),
                ("ISY-135", "Empty states for releases", CLOSED_STATE),
                ("ISY-139", "Accessible status tooltips", CLOSED_STATE),
            ]),
            ("sprint-22", "Sprint 22 - Performance", [
                ("ISY-142", "Cache workspace metadata", CLOSED_STATE),
                ("ISY-147", "Paginate user story search", "in progress"),
            ]),
            ("sprint-23", "Sprint 23 - Payments", [
                ("ISY-151", "Retry failed payment webhooks", CLOSED_STATE),
                ("ISY-153", "Show payment audit trail", "new"),
            ]),
            ("sprint-24", "Sprint 24 - Accessibility", [
                ("ISY-158", "Keyboard navigation for tables", "new"),
            ]),
        ]
        for sprint_id, name, stories in sprints:
            self._sprints[sprint_id] = {
                "id": sprint_id,
                "name": name,
                "release_id": None,
                "user_stories": [
                    {"id": story_id, "title": title, "state": state}
                    for story_id, title, state in stories
                ],
            }

        releases = [
            ("release-1", "Release name lorem ipsum", "Shipped", "2025-09-12",
             ["sprint-18"], None),
            ("release-2", "Feature rollout Q3", "Shipped", "2025-10-01",
             ["sprint-19"], None),
            ("release-3", "Bug fix marathon", "Deprecated", "2025-08-15",
             ["sprint-20"],
             "This sprint has been deprecated as it was created before Azure "
             "Devops integration."),
            ("release-4", "UI redesign sprint", "Active", "2025-09-05",
             ["sprint-21"], None),
            ("release-5", "Performance improvements", "Draft", "2025-09-25",
             ["sprint-22"], None),
        ]
        for release_id, name, status, target, sprint_ids, note in releases:
            self._releases[release_id] = {
                "id": release_id,
                "name": name,
                "status": status,
                "target_date": target,
                "note": note,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "sprint_ids": list(sprint_ids),
            }
            for sprint_id in sprint_ids:
                self._sprints[sprint_id]["release_id"] = release_id
