#!/usr/bin/env python3
"""Local button-to-PR bridge for OpenHands Cloud.

Your web app runs on your machine. Pressing the button calls POST /api/run here.
This server starts an OpenHands Cloud conversation against the selected repo with
a prompt that instructs the agent to open a pull request. It then polls the
conversation and streams status back to the page until it finds the PR URL.

Only the Python standard library is required.

Environment:
  OPENHANDS_API_KEY   OpenHands Cloud API key (falls back to OPENHANDS_CLOUD_API_KEY)
  GITHUB_TOKEN        GitHub token the agent uses to clone/push. Optional but
                      strongly recommended for private repos.
  AZURE_DEVOPS_TOKEN  Azure DevOps personal access token, used the same way for
                      Azure DevOps repositories. Optional but recommended.
  CLOUD_BASE          Default: https://app.all-hands.dev
  BRIDGE_PORT         Default: 8765
  NIGHTLY_PATROL      Optional JSON enabling the nightly PR patrol (#12), e.g.
                      {"provider": "github", "repo": "owner/name", "hour": 2}
                      Starts one patrol run per day at the given local hour.
  OTP_DEV_MODE        Set to 1 to return the one-time login code in the
                      /api/auth/request-otp response (demos and tests). The code
                      is always printed to this console.
  OTP_TTL_SECONDS     Lifetime of a one-time code. Default: 300.
  SESSION_TTL_SECONDS Lifetime of a login session. Default: 43200 (12 hours).

Per run the page can override the token for the selected provider; the value is
forwarded to the sandbox and never stored or logged by the bridge.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

CLOUD_BASE = os.environ.get("CLOUD_BASE", "https://app.all-hands.dev").rstrip("/")
API_KEY = os.environ.get("OPENHANDS_API_KEY") or os.environ.get("OPENHANDS_CLOUD_API_KEY") or "sk-oh-X07oeOzlFPPx3uJcgsCuaVXsrZ1ocNKl"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
PORT = int(os.environ.get("BRIDGE_PORT", "8765"))

# Feature #12 (POC): optional nightly PR-patrol schedule, see NIGHTLY_PATROL in
# the module docstring. Checked every 10 minutes by nightly_patrol_loop().
NIGHTLY_PATROL = os.environ.get("NIGHTLY_PATROL", "")

# --- One-time-code login ---------------------------------------------------
# The page requires a signed-in session before it can start runs or list
# branches. Signing in is a two-step email flow: request a code, then exchange
# the code for a session cookie. Codes are stored hashed, single use, and
# expire quickly. There is no email provider in this local bridge, so the code
# is printed to the console by default; set OTP_DEV_MODE=1 to also return it in
# the response body for demos and tests.
OTP_TTL_SECONDS = int(os.environ.get("OTP_TTL_SECONDS", "300"))
OTP_MAX_ATTEMPTS = int(os.environ.get("OTP_MAX_ATTEMPTS", "5"))
OTP_RESEND_COOLDOWN = int(os.environ.get("OTP_RESEND_COOLDOWN", "30"))
OTP_WINDOW_SECONDS = int(os.environ.get("OTP_WINDOW_SECONDS", "600"))
OTP_MAX_PER_WINDOW = int(os.environ.get("OTP_MAX_PER_WINDOW", "5"))
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", str(12 * 60 * 60)))
SESSION_COOKIE = "ohb_session"
OTP_DEV_MODE = os.environ.get("OTP_DEV_MODE", "").strip().lower() not in ("", "0", "false", "no")
EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

# Providers the bridge knows how to talk to. GitHub is the default so existing
# callers keep working without sending a provider field.
DEFAULT_PROVIDER = "github"
PROVIDERS = ("github", "azure_devops")

# Secret name the sandbox reads for each provider, and the environment variable
# that supplies a default token when the page does not send one.
PROVIDER_SECRET_NAME = {"github": "github_token", "azure_devops": "azure_devops_token"}
PROVIDER_TOKEN_ENV = {"github": "GITHUB_TOKEN", "azure_devops": "AZURE_DEVOPS_TOKEN"}

# Repository format and the matching PR/MR URL shape differ per provider.
# Azure DevOps repositories are organization/project/repository.
REPO_PATTERN = {
    "github": r"[\w.-]+/[\w.-]+",
    "azure_devops": r"[A-Za-z0-9._\- ]+/[A-Za-z0-9._\- ]+/[A-Za-z0-9._\- ]+",
}

PROVIDER_TOKENS = {
    provider: os.environ.get(env, "") for provider, env in PROVIDER_TOKEN_ENV.items()
}

# Conversations are one-shot per button press. State lives in memory.
RUNS: dict[str, dict] = {}
RUNS_LOCK = threading.Lock()

PR_PATTERNS = [
    re.compile(r"https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+"),
    re.compile(r"https?://[\w.-]+/[\w./-]+/-/merge_requests/\d+"),
    # Azure DevOps: https://dev.azure.com/{org}/{project}/_git/{repo}/pullrequest/{n}
    re.compile(r"https?://dev\.azure\.com/[\w.-]+/[\w.-]+/_git/[\w.-]+/pullrequest/\d+"),
    # Legacy Azure DevOps host: https://{org}.visualstudio.com/{project}/_git/{repo}/pullrequest/{n}
    re.compile(r"https?://[\w.-]+\.visualstudio\.com/[\w.-]+/_git/[\w.-]+/pullrequest/\d+"),
]

# Only these event kinds describe what the agent actually did. State/system
# events (e.g. ConversationStateUpdateEvent) carry the full conversation config,
# whose loaded skill documentation contains example PR URLs from unrelated repos.
AGENT_EVENT_KINDS = {"MessageEvent", "ActionEvent", "ObservationEvent"}


def build_ssl_context() -> ssl.SSLContext:
    """Return a verifying SSL context, preferring certifi's CA bundle.

    Python from python.org on macOS ships without a CA trust store, so HTTPS
    fails with CERTIFICATE_VERIFY_FAILED. certifi (or an explicit SSL_CERT_FILE)
    provides the missing roots.
    """
    env_file = os.environ.get("SSL_CERT_FILE")
    if env_file and os.path.exists(env_file):
        return ssl.create_default_context(cafile=env_file)
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


SSL_CONTEXT = build_ssl_context()


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:500]}")
        self.status = status
        self.body = body


def api_request(
    method: str, path: str, body: dict | None = None, timeout: int = 60
) -> Any:
    """Call the Cloud API. Returns parsed JSON (a dict or a list)."""
    if not API_KEY:
        raise ApiError(0, "OPENHANDS_API_KEY is not set in the server environment.")
    url = f"{CLOUD_BASE}/api/v1{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {API_KEY}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raise ApiError(exc.code, exc.read().decode(errors="replace")) from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise ApiError(
                0,
                "TLS certificate verification failed. Python has no CA trust store. "
                "Fix: pip install certifi, or set SSL_CERT_FILE to a CA bundle "
                f"(original: {reason}).",
            ) from None
        raise ApiError(0, f"Could not reach {url}: {reason}") from None


def first_item(data: Any) -> dict:
    """Batch endpoints with ids= return a bare list; search endpoints return {items: [...]}."""
    if isinstance(data, list):
        item = data[0] if data else None
    elif isinstance(data, dict):
        items = data.get("items") or []
        item = items[0] if items else None
    else:
        item = None
    return item if isinstance(item, dict) else {}


def http_json(
    url: str, headers: dict[str, str], timeout: int = 30
) -> tuple[int, Any]:
    """GET url and return (status, parsed_json_or_text). Never raises for HTTP errors."""
    req = urllib.request.Request(url, method="GET")
    req.add_header("Accept", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
            raw = resp.read().decode(errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")
    except urllib.error.URLError as exc:
        raise ApiError(0, f"Could not reach {url}: {exc.reason}") from None


def _github_branches(repo: str, token: str) -> list[str]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    status, data = http_json(
        f"https://api.github.com/repos/{repo}/branches?per_page=100", headers
    )
    if status == 200 and isinstance(data, list):
        return [b["name"] for b in data if isinstance(b, dict) and b.get("name")]
    if token and status in (401, 403):
        raise ApiError(status, "GitHub rejected the token while listing branches.")
    return []


def _azure_branches(repo: str, token: str) -> list[str]:
    parts = repo.split("/")
    if len(parts) != 3:
        raise ApiError(400, "Azure DevOps repo must be organization/project/repository")
    org, project, name = parts
    auth = base64.b64encode(f":{token}".encode()).decode()
    url = (
        f"https://dev.azure.com/{org}/{project}/_apis/git/repositories/"
        f"{urllib.parse.quote(name)}/refs?filter=heads&api-version=7.1"
    )
    status, data = http_json(url, {"Authorization": f"Basic {auth}"})
    if status != 200:
        raise ApiError(status, str(data))
    refs = data.get("value", []) if isinstance(data, dict) else []
    prefix = "refs/heads/"
    return [r["name"][len(prefix):] for r in refs if str(r.get("name", "")).startswith(prefix)]


def _cloud_branches(repo: str, provider: str) -> list[str]:
    """Fall back to OpenHands Cloud, which lists branches with the account's
    linked provider credentials when the bridge has no token of its own."""
    query = urllib.parse.urlencode(
        {"provider": provider, "repository": repo, "query": "", "limit": 100}
    )
    data = api_request("GET", f"/git/branches/search?{query}")
    items = data.get("items", []) if isinstance(data, dict) else []
    return [b["name"] for b in items if isinstance(b, dict) and b.get("name")]


AZURE_TOKEN_HELP = (
    "Azure DevOps needs a personal access token to list branches. "
    "Paste one, or set AZURE_DEVOPS_TOKEN on the server."
)


def list_branches(provider: str, repo: str, token: str) -> list[str]:
    """Return branch names for repo, using the token when one is available.

    A token is required for private repositories and for Azure DevOps. When no
    token is given, GitHub public repositories still list unauthenticated, and
    other cases fall back to OpenHands Cloud's linked provider credentials.
    """
    token = token or PROVIDER_TOKENS.get(provider, "")

    if provider == "github":
        names = _github_branches(repo, token)
    elif provider == "azure_devops":
        names = _azure_branches(repo, token) if token else []
    else:
        names = []
    if names:
        return sorted(set(names))

    # No token, or the token returned nothing. Try OpenHands Cloud, which uses
    # the provider credentials linked to the account.
    if not token and API_KEY:
        try:
            names = _cloud_branches(repo, provider)
        except ApiError:
            names = []
        if names:
            return sorted(set(names))

    if provider == "azure_devops" and not token:
        raise ApiError(401, AZURE_TOKEN_HELP)
    return []


def find_pr_urls(text: str) -> list[str]:
    """All PR/MR URLs in text, in order of appearance."""
    return [m.group(0) for pattern in PR_PATTERNS for m in pattern.finditer(text)]


def extract_pr_url(text: str) -> str | None:
    urls = find_pr_urls(text)
    return urls[0] if urls else None


def pr_url_from_record(record: dict, conversation_id: str) -> str | None:
    """Prefer the structured pr_number field over scanning event text."""
    raw = record.get("pr_number")
    if isinstance(raw, list):
        number = raw[-1] if raw else None
    else:
        number = raw
    repo = record.get("selected_repository")
    provider = record.get("git_provider")
    if not number or not repo:
        return None
    if provider == "gitlab":
        return f"https://gitlab.com/{repo}/-/merge_requests/{number}"
    if provider == "azure_devops":
        return azure_pr_url(repo, number)
    if provider == "github" or provider is None:
        return f"https://github.com/{repo}/pull/{number}"
    return None


def azure_pr_url(repo: str, number: Any) -> str | None:
    """Azure DevOps PR URLs are org/project/_git/repo/pullrequest/n."""
    parts = repo.split("/")
    if len(parts) != 3:
        return None
    org, project, name = parts
    return (
        f"https://dev.azure.com/{org}/{project}/_git/{name}/pullrequest/{number}"
    )


def scan_events_for_pr(
    conversation_id: str, expected_repo: str | None = None, provider: str | None = None
) -> str | None:
    """Fallback: look for a PR URL in what the agent actually produced.

    Two filters prevent false positives:
    - only agent-originated event kinds are scanned, so config/state blobs (whose
      loaded skill docs contain example PR URLs) are ignored;
    - when expected_repo is given, only links to that repository are accepted.

    The events endpoint caps limit at 100.
    """
    data = api_request(
        "GET", f"/conversation/{conversation_id}/events/search?limit=100"
    )
    if not isinstance(data, dict):
        return None
    for event in data.get("items", []):
        if event.get("kind") not in AGENT_EVENT_KINDS:
            continue
        for url in find_pr_urls(json.dumps(event)):
            if expected_repo and not _url_matches_repo(url, expected_repo, provider):
                continue
            return url
    return None


def scan_final_message(conversation_id: str) -> str | None:
    """Last agent message text — the run summary (e.g. a PR review verdict)."""
    data = api_request("GET", f"/conversation/{conversation_id}/events/search?limit=100")
    if not isinstance(data, dict):
        return None
    last_text = None
    for event in data.get("items", []):
        if event.get("kind") != "MessageEvent":
            continue
        message = event.get("llm_message") or event.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        text = None
        if isinstance(content, list):
            text = " ".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            ).strip()
        elif isinstance(content, str):
            text = content.strip()
        if text:
            last_text = text
    return last_text


def _url_matches_repo(url: str, repo: str, provider: str | None = None) -> bool:
    """True if the PR/MR URL belongs to repo (owner/name or org/project/name).

    Each provider interleaves the repository path with its own segments:
    GitHub uses owner/name directly, GitLab inserts /-/, and Azure DevOps
    inserts /_git/ between the project and the repository.
    """
    parts = repo.split("/")
    if provider == "azure_devops" or len(parts) == 3:
        if len(parts) != 3:
            return False
        org, project, name = parts
        return f"/{org}/{project}/_git/{name}/" in url
    return f"/{repo}/" in url or url.rstrip("/").endswith(f"/{repo}")


def set_state(run_id: str, **fields) -> None:
    with RUNS_LOCK:
        if run_id in RUNS:
            RUNS[run_id].update(fields)
            RUNS[run_id]["updated_at"] = time.time()


def get_state(run_id: str) -> dict | None:
    with RUNS_LOCK:
        run = RUNS.get(run_id)
        return dict(run) if run else None


def run_worker(
    run_id: str,
    prompt: str,
    repo: str,
    branch: str | None,
    provider: str,
    token: str,
    expect_pr: bool = True,
) -> None:
    """Start the Cloud conversation and poll it until a PR URL appears or it ends.

    When expect_pr is False (PR checker), the run ends when the agent finishes and
    the agent's final message is captured as the run summary.
    """
    try:
        payload: dict = {
            "initial_message": {"content": [{"type": "text", "text": prompt}]},
            "selected_repository": repo,
            "title": f"[bridge] {repo}",
        }
        if branch:
            payload["selected_branch"] = branch
        if token:
            # Forward the provider token to the sandbox so the agent can clone and
            # push. Without it, only public repositories work.
            payload["secrets"] = {PROVIDER_SECRET_NAME[provider]: token}
        payload["git_provider"] = provider

        start = api_request("POST", "/app-conversations", payload, timeout=90)
        start_task_id = start.get("id")
        conversation_id = start.get("app_conversation_id")
        set_state(
            run_id,
            status="starting",
            start_task_id=start_task_id,
            conversation_id=conversation_id,
        )

        deadline = time.time() + 60 * 30  # 30 minute ceiling
        while time.time() < deadline:
            time.sleep(4)
            if not conversation_id:
                task = first_item(
                    api_request(
                        "GET", f"/app-conversations/start-tasks?ids={start_task_id}"
                    )
                )
                task_status = task.get("status")
                conversation_id = task.get("app_conversation_id")
                if conversation_id:
                    set_state(run_id, conversation_id=conversation_id, status="starting")
                elif task_status == "ERROR":
                    # The sandbox never came up (e.g. the provider rejected the
                    # token, or the repository could not be cloned). The detail
                    # field carries the reason; surface it instead of waiting.
                    detail = task.get("detail") or (
                        "The conversation failed to start (start task reported ERROR)."
                    )
                    if not token and (
                        "auth" in detail.lower() or "remote url" in detail.lower()
                    ):
                        detail += (
                            f" No token was provided for {provider}. Add a personal "
                            "access token in the page, or set the matching environment "
                            "variable on the server."
                        )
                    set_state(run_id, status="error", error=detail)
                    return
                else:
                    set_state(
                        run_id,
                        status="starting",
                        start_task_status=task_status,
                        start_task_detail=task.get("detail"),
                    )
                    continue

            record = first_item(
                api_request("GET", f"/app-conversations?ids={conversation_id}")
            )
            execution_status = record.get("execution_status") or "running"
            set_state(
                run_id,
                status="running",
                execution_status=execution_status,
                conversation_ui_url=record.get("conversation_ui_url")
                or f"{CLOUD_BASE}/canvas/conversations/{conversation_id}",
            )

            if expect_pr:
                pr_url = pr_url_from_record(
                    record, conversation_id
                ) or scan_events_for_pr(
                    conversation_id, expected_repo=repo, provider=provider
                )
                if pr_url:
                    set_state(run_id, status="pr_found", pr_url=pr_url)
                    return

            if execution_status in ("finished", "error", "stopped", "stuck"):
                summary = None
                if not expect_pr and execution_status == "finished":
                    try:
                        summary = scan_final_message(conversation_id)
                    except Exception:  # noqa: BLE001 - summary is best-effort
                        summary = None
                set_state(run_id, status=execution_status, summary=summary)
                return

        timeout_error = (
            "Timed out waiting for a pull request."
            if expect_pr
            else "Timed out waiting for the agent to finish."
        )
        set_state(run_id, status="timeout", error=timeout_error)
    except ApiError as exc:
        set_state(run_id, status="error", error=str(exc))
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        set_state(run_id, status="error", error=f"{type(exc).__name__}: {exc}")


def build_prompt(
    repo: str,
    branch: str | None,
    user_story: str,
    acceptance_criteria: str,
    provider: str,
) -> str:
    if provider == "azure_devops":
        pr_url_hint = (
            "https://dev.azure.com/<organization>/<project>/_git/<repository>/pullrequest/<number>"
        )
    else:
        pr_url_hint = "https://github.com/<owner>/<repo>/pull/<number>"
    lines = [
        "You are working in a git repository. Open a pull request when done.",
        "",
        f"Repository: {repo}",
        f"Git provider: {provider}",
        f"Base branch: {branch or 'the repository default branch'}",
        "",
        "User Story:",
        user_story.strip(),
    ]
    criteria = [
        line.strip().lstrip("-*• ").strip()
        for line in (acceptance_criteria or "").splitlines()
        if line.strip()
    ]
    if criteria:
        lines.append("")
        lines.append("Acceptance Criteria:")
        lines.extend(f"- {criterion}" for criterion in criteria)
    lines.extend(
        [
            "",
            "Requirements:",
            "- Clone the repository and create a new branch for your changes.",
            "- Implement the user story and satisfy every acceptance criterion.",
            "- Run any relevant tests or checks.",
            "- Commit your changes and push the branch to the remote.",
            "- Open a pull request against the base branch.",
            "- Finish by printing the full pull request URL on its own line,",
            f"  in the form {pr_url_hint}.",
        ]
    )
    return "\n".join(lines)


TASK_TYPES = ("user_story", "pr_check", "deps", "pr_patrol", "impact")

# POC: dependency updates support one language for now.
SUPPORTED_DEP_LANGUAGES = ("javascript",)


def build_pr_check_prompt(
    repo: str,
    pr_url: str,
    criteria: str,
    provider: str,
    token_env: str,
) -> str:
    lines = [
        "You are working in a git repository. Review an EXISTING pull request; do not open a new one.",
        "",
        f"Repository: {repo}",
        f"Git provider: {provider}",
        f"Pull request: {pr_url}",
        "",
        "Steps:",
        "- Clone the repository and check out the pull request locally",
        "  (for example with `gh pr checkout`, or by fetching the PR ref).",
        "- Review the diff for correctness, bugs, security issues, and style.",
        "- Run the project's tests, linters, or build if they are available.",
        "- Post your findings as a comment (or review) on the pull request itself",
        f"  using the {provider} API and the token in the sandbox environment",
        f"  variable {token_env}. Keep it concise: summary, issues found, test results.",
    ]
    review_criteria = [
        line.strip().lstrip("-*• ").strip()
        for line in (criteria or "").splitlines()
        if line.strip()
    ]
    if review_criteria:
        lines.append("")
        lines.append(
            "Check the PR against these acceptance criteria and say, for each, whether it is met:"
        )
        lines.extend(f"- {criterion}" for criterion in review_criteria)
    lines.extend(
        [
            "",
            "Finish by printing a final verdict line, exactly one of:",
            "VERDICT: APPROVED",
            "VERDICT: CHANGES_REQUESTED",
        ]
    )
    return "\n".join(lines)


def build_deps_prompt(
    repo: str, branch: str | None, dep_language: str, provider: str
) -> str:
    if provider == "azure_devops":
        pr_url_hint = (
            "https://dev.azure.com/<organization>/<project>/_git/<repository>/pullrequest/<number>"
        )
    else:
        pr_url_hint = "https://github.com/<owner>/<repo>/pull/<number>"
    if dep_language == "javascript":
        task_lines = [
            "Task: Update dependencies (JavaScript / package.json).",
            "",
            "- Read package.json at the repository root.",
            '- For every entry in "dependencies" and "devDependencies", bump the',
            "  version to the latest release within the SAME major version",
            "  (for example 4.2.1 -> 4.7.0). Never change the major version.",
            "- Skip packages that are already at the latest same-major version.",
            '- Apply the bumps, then run "npm install" to update package-lock.json.',
            "- Run the project's test/build script if one exists. If a same-major",
            "  upgrade breaks the build or tests, revert that one package.",
        ]
    else:  # not reachable today; SUPPORTED_DEP_LANGUAGES has one entry
        task_lines = ["Task: Update dependencies."]
    lines = [
        "You are working in a git repository. Open a pull request when done.",
        "",
        f"Repository: {repo}",
        f"Git provider: {provider}",
        f"Base branch: {branch or 'the repository default branch'}",
        "",
    ]
    lines.extend(task_lines)
    lines.extend(
        [
            "",
            "Requirements:",
            "- Clone the repository and create a new branch for your changes.",
            "- Commit your changes and push the branch to the remote.",
            "- Open a pull request against the base branch.",
            "- Finish by printing the full pull request URL on its own line,",
            f"  in the form {pr_url_hint}.",
        ]
    )
    return "\n".join(lines)


def build_pr_patrol_prompt(
    repo: str, branch: str | None, provider: str, token_env: str, max_prs: int
) -> str:
    """Feature #12 (POC): review every open PR in the repository."""
    return "\n".join(
        [
            "You are working in a git repository. Patrol the open pull requests.",
            "Do NOT open any new pull request and do NOT modify any files.",
            "",
            f"Repository: {repo}",
            f"Git provider: {provider}",
            f"Base branch for comparisons: {branch or 'the repository default branch'}",
            f"Max PRs to review: {max_prs} (oldest first)",
            "",
            "Steps:",
            f"- List the open pull requests using the {provider} API with the token",
            f"  in the sandbox environment variable {token_env} (on GitHub, `gh pr list`",
            "  also works). Take the oldest ones first, up to the max.",
            "- For each PR: check it out, review the diff for correctness, bugs,",
            "  security issues, and style, and run tests/linters if they are quick.",
            "- Post exactly one concise comment per PR: summary, issues found, test",
            "  results, and a final line exactly VERDICT: APPROVED or",
            "  VERDICT: CHANGES_REQUESTED.",
            "- Never approve, merge, close, or label anything. Comments only.",
            "",
            "Finish with a short patrol report: one line per PR (number, title,",
            "verdict), then a final line exactly in this form:",
            "PATROL SUMMARY: <approved> of <total> approved",
        ]
    )


def build_impact_prompt(
    repo: str, branch: str | None, change: str, focus: str, provider: str
) -> str:
    """Feature #14 (POC): map a proposed change to affected components and risk."""
    lines = [
        "You are analyzing a git repository. This is READ-ONLY analysis:",
        "do not modify any files and do not create branches or pull requests.",
        "",
        f"Repository: {repo}",
        f"Git provider: {provider}",
        f"Branch to analyze: {branch or 'the repository default branch'}",
        "",
        "Proposed change:",
        change.strip(),
    ]
    focus_areas = [
        line.strip().lstrip("-*• ").strip()
        for line in (focus or "").splitlines()
        if line.strip()
    ]
    if focus_areas:
        lines.append("")
        lines.append("Areas of particular concern:")
        lines.extend(f"- {area}" for area in focus_areas)
    lines.extend(
        [
            "",
            "Steps:",
            "- Clone the repository and explore its structure (read only).",
            "- Identify every component, module, and file the proposed change would",
            "  touch, including indirect effects (tests, configs, docs, CI).",
            "- Look at existing tests and coverage around those areas, dependencies",
            "  that could break, and anything else that looks risky.",
            "",
            "Report format:",
            "1. Affected areas - bullet list: path/component and why it is affected.",
            "2. Risks - bullet list with severity (low/medium/high) and why.",
            "3. Suggested tests - what to add or run before merging.",
            "4. Estimate - small / medium / large.",
            "",
            "Finish with a final line exactly one of:",
            "RISK: LOW",
            "RISK: MEDIUM",
            "RISK: HIGH",
        ]
    )
    return "\n".join(lines)


def start_run(
    provider: str,
    repo: str,
    branch: str | None,
    token: str,
    task_type: str,
    prompt: str,
    expect_pr: bool,
) -> str:
    """Create a run record and launch its worker thread. Returns the run id."""
    run_id = uuid.uuid4().hex
    with RUNS_LOCK:
        RUNS[run_id] = {
            "run_id": run_id,
            "status": "queued",
            "provider": provider,
            "repo": repo,
            "branch": branch,
            "task_type": task_type,
            "created_at": time.time(),
        }
    threading.Thread(
        target=run_worker,
        args=(run_id, prompt, repo, branch, provider, token, expect_pr),
        daemon=True,
    ).start()
    return run_id


# Feature #12 (POC): a bare-bones nightly scheduler. When the NIGHTLY_PATROL
# environment variable holds JSON config, one patrol run is started per day at
# the configured local hour. State is a single in-memory date, so a bridge
# restart resets it (worst case: the patrol runs twice in one day).
_PATROL_STATE = {"last_day": None}


def nightly_patrol_loop() -> None:
    while True:
        try:
            cfg = json.loads(NIGHTLY_PATROL) if NIGHTLY_PATROL.strip() else None
            if isinstance(cfg, dict) and cfg.get("repo"):
                now = time.localtime()
                today = time.strftime("%Y-%m-%d", now)
                if (
                    now.tm_hour == int(cfg.get("hour", 2))
                    and _PATROL_STATE["last_day"] != today
                ):
                    _PATROL_STATE["last_day"] = today
                    provider = (cfg.get("provider") or DEFAULT_PROVIDER).strip()
                    repo = str(cfg["repo"]).strip()
                    branch = (cfg.get("branch") or "").strip() or None
                    token = (cfg.get("token") or "").strip() or PROVIDER_TOKENS.get(
                        provider, ""
                    )
                    max_prs = max(1, min(50, int(cfg.get("max_prs", 10))))
                    prompt = build_pr_patrol_prompt(
                        repo,
                        branch,
                        provider,
                        PROVIDER_TOKEN_ENV.get(provider, "PROVIDER_TOKEN"),
                        max_prs,
                    )
                    run_id = start_run(
                        provider, repo, branch, token, "pr_patrol", prompt, False
                    )
                    print(f"[nightly patrol] started run {run_id} for {repo}")
        except Exception as exc:  # noqa: BLE001 - scheduler must never crash the bridge
            print(f"[nightly patrol] error: {exc}", file=sys.stderr)
        time.sleep(600)


class AuthError(RuntimeError):
    """A login request that cannot be served; `status` is the HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# challenge_id -> {email, code_hash, expires_at, attempts}
OTP_CHALLENGES: dict[str, dict] = {}
# session token -> {email, expires_at}
SESSIONS: dict[str, dict] = {}
# email -> recent request timestamps, for the resend cooldown and hourly cap
OTP_REQUESTS: dict[str, list[float]] = {}
AUTH_LOCK = threading.Lock()
# Salts the code hashes so a leaked in-memory digest is not directly usable.
OTP_SECRET = secrets.token_bytes(32)


def normalize_email(value: str) -> str:
    email = (value or "").strip().lower()
    if not EMAIL_PATTERN.fullmatch(email):
        raise AuthError(400, "a valid email address is required")
    return email


def _hash_code(challenge_id: str, code: str) -> str:
    return hmac.new(
        OTP_SECRET, f"{challenge_id}:{code}".encode(), hashlib.sha256
    ).hexdigest()


def _generate_otp() -> str:
    """Return a random six-digit code. Tests patch this for a fixed value."""
    return f"{secrets.randbelow(1_000_000):06d}"


def _deliver_otp(email: str, code: str) -> None:
    """Hand the code to the user. The local bridge has no mail provider."""
    ttl_minutes = max(1, OTP_TTL_SECONDS // 60)
    sys.stderr.write(
        f"\n[otp] login code for {email}: {code} (valid for {ttl_minutes} min)\n"
    )
    sys.stderr.flush()


def request_otp(raw_email: str) -> dict:
    email = normalize_email(raw_email)
    now = time.time()
    with AUTH_LOCK:
        recent = [t for t in OTP_REQUESTS.get(email, []) if now - t < OTP_WINDOW_SECONDS]
        if recent and now - recent[-1] < OTP_RESEND_COOLDOWN:
            wait = int(OTP_RESEND_COOLDOWN - (now - recent[-1])) + 1
            raise AuthError(429, f"wait {wait}s before requesting another code")
        if len(recent) >= OTP_MAX_PER_WINDOW:
            raise AuthError(429, "too many codes requested; try again later")
        recent.append(now)
        OTP_REQUESTS[email] = recent

        # A new request supersedes any outstanding code for the same email.
        for challenge_id in [k for k, v in OTP_CHALLENGES.items() if v["email"] == email]:
            OTP_CHALLENGES.pop(challenge_id, None)

        challenge_id = secrets.token_urlsafe(24)
        code = _generate_otp()
        OTP_CHALLENGES[challenge_id] = {
            "email": email,
            "code_hash": _hash_code(challenge_id, code),
            "expires_at": now + OTP_TTL_SECONDS,
            "attempts": 0,
        }
    _deliver_otp(email, code)
    result = {
        "challenge_id": challenge_id,
        "email": email,
        "expires_in": OTP_TTL_SECONDS,
        "resend_after": OTP_RESEND_COOLDOWN,
        "delivery": "console",
    }
    if OTP_DEV_MODE:
        result["dev_code"] = code
    return result


def verify_otp(challenge_id: str, raw_code: str) -> tuple[str, str]:
    """Return (session_token, email) for a valid code, raising AuthError otherwise."""
    code = (raw_code or "").strip()
    now = time.time()
    with AUTH_LOCK:
        challenge = OTP_CHALLENGES.get(challenge_id or "")
        if challenge is None:
            raise AuthError(401, "code is invalid or has expired")
        if challenge["expires_at"] < now:
            OTP_CHALLENGES.pop(challenge_id, None)
            raise AuthError(401, "code is invalid or has expired")
        if challenge["attempts"] >= OTP_MAX_ATTEMPTS:
            OTP_CHALLENGES.pop(challenge_id, None)
            raise AuthError(429, "too many incorrect attempts; request a new code")
        if not hmac.compare_digest(challenge["code_hash"], _hash_code(challenge_id, code)):
            challenge["attempts"] += 1
            remaining = OTP_MAX_ATTEMPTS - challenge["attempts"]
            if remaining <= 0:
                OTP_CHALLENGES.pop(challenge_id, None)
                raise AuthError(429, "too many incorrect attempts; request a new code")
            raise AuthError(401, f"incorrect code ({remaining} attempt(s) left)")

        OTP_CHALLENGES.pop(challenge_id, None)
        email = challenge["email"]
        token = secrets.token_urlsafe(32)
        SESSIONS[token] = {"email": email, "expires_at": now + SESSION_TTL_SECONDS}
        # Opportunistically drop expired sessions; the map is small.
        for stale in [k for k, v in SESSIONS.items() if v["expires_at"] < now]:
            SESSIONS.pop(stale, None)
    return token, email


def session_email(token: str) -> str | None:
    if not token:
        return None
    with AUTH_LOCK:
        session = SESSIONS.get(token)
        if session is None:
            return None
        if session["expires_at"] < time.time():
            SESSIONS.pop(token, None)
            return None
        return session["email"]


def drop_session(token: str) -> None:
    with AUTH_LOCK:
        SESSIONS.pop(token or "", None)


def session_cookie(token: str) -> str:
    attrs = [
        f"{SESSION_COOKIE}={token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        f"Max-Age={SESSION_TTL_SECONDS}",
    ]
    return "; ".join(attrs)


def cleared_session_cookie() -> str:
    return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"


class Handler(BaseHTTPRequestHandler):
    server_version = "OHBridge/1.0"

    def log_message(self, fmt, *args):  # keep the console readable
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(
        self,
        code: int,
        content_type: str,
        body: bytes,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self, code: int, obj: dict, headers: dict[str, str] | None = None
    ) -> None:
        self._send(code, "application/json", json.dumps(obj).encode(), headers)

    def _session_token(self) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE:
                return value
        return ""

    def _current_email(self) -> str | None:
        return session_email(self._session_token())

    def _require_session(self) -> str | None:
        """Return the signed-in email, or answer 401 and return None."""
        email = self._current_email()
        if email is None:
            self._send_json(401, {"error": "sign in with a one-time code first"})
        return email

    def do_GET(self):  # noqa: N802
        path = self.path.partition("?")[0]
        if path in ("/", "/index.html"):
            html = (HERE / "index.html").read_bytes()
            self._send(200, "text/html; charset=utf-8", html)
            return
        if path == "/api/auth/session":
            email = self._current_email()
            self._send_json(
                200,
                {
                    "authenticated": email is not None,
                    "email": email,
                    "dev_mode": OTP_DEV_MODE,
                },
            )
            return
        if path == "/api/health":
            self._send_json(
                200,
                {
                    "ok": bool(API_KEY),
                    "cloud_base": CLOUD_BASE,
                    "providers": list(PROVIDERS),
                    "tokens": {p: bool(PROVIDER_TOKENS.get(p)) for p in PROVIDERS},
                },
            )
            return
        if path.startswith("/api/status/"):
            if self._require_session() is None:
                return
            run_id = path.rsplit("/", 1)[-1]
            state = get_state(run_id)
            if state is None:
                self._send_json(404, {"error": "unknown run"})
            else:
                self._send_json(200, state)
            return
        self._send_json(404, {"error": "not found"})

    def _handle_branches(self, provider: str, repo: str, token: str) -> None:
        if provider not in PROVIDERS:
            self._send_json(400, {"error": f"provider must be one of {list(PROVIDERS)}"})
            return
        if not re.fullmatch(REPO_PATTERN[provider], repo):
            self._send_json(400, {"error": f"invalid repository for {provider}"})
            return
        try:
            branches = list_branches(provider, repo, token)
        except ApiError as exc:
            self._send_json(502, {"error": str(exc)})
            return
        self._send_json(200, {"branches": branches})

    def do_POST(self):  # noqa: N802
        auth_paths = (
            "/api/auth/request-otp",
            "/api/auth/verify-otp",
            "/api/auth/logout",
        )
        if self.path not in ("/api/run", "/api/branches") + auth_paths:
            self._send_json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON body"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "invalid JSON body"})
            return

        if self.path == "/api/auth/request-otp":
            try:
                result = request_otp(payload.get("email") or "")
            except AuthError as exc:
                self._send_json(exc.status, {"error": str(exc)})
                return
            self._send_json(202, result)
            return

        if self.path == "/api/auth/verify-otp":
            try:
                token, email = verify_otp(
                    payload.get("challenge_id") or "", payload.get("code") or ""
                )
            except AuthError as exc:
                self._send_json(exc.status, {"error": str(exc)})
                return
            self._send_json(
                200,
                {"authenticated": True, "email": email},
                {"Set-Cookie": session_cookie(token)},
            )
            return

        if self.path == "/api/auth/logout":
            drop_session(self._session_token())
            self._send_json(
                200, {"authenticated": False}, {"Set-Cookie": cleared_session_cookie()}
            )
            return

        if self._require_session() is None:
            return

        if self.path == "/api/branches":
            # POST keeps the token out of the URL (and therefore out of logs).
            self._handle_branches(
                (payload.get("provider") or DEFAULT_PROVIDER).strip(),
                (payload.get("repo") or "").strip(),
                (payload.get("token") or "").strip(),
            )
            return

        provider = (payload.get("provider") or DEFAULT_PROVIDER).strip()
        repo = (payload.get("repo") or "").strip()
        user_story = (payload.get("user_story") or "").strip()
        acceptance_criteria = (payload.get("acceptance_criteria") or "").strip()
        instruction = (payload.get("instruction") or "").strip()
        # Backward compatibility: a bare instruction is treated as the user story.
        if not user_story and instruction:
            user_story = instruction
        branch = (payload.get("branch") or "").strip() or None
        token = (payload.get("token") or "").strip() or PROVIDER_TOKENS.get(provider, "")
        task_type = (payload.get("task_type") or "user_story").strip() or "user_story"
        pr_url = (payload.get("pr_url") or "").strip()
        dep_language = (payload.get("dep_language") or "").strip() or "javascript"
        max_prs_raw = (payload.get("max_prs") or "").strip() or "10"
        try:
            max_prs = max(1, min(50, int(max_prs_raw)))
        except ValueError:
            max_prs = 10

        if provider not in PROVIDERS:
            self._send_json(400, {"error": f"provider must be one of {list(PROVIDERS)}"})
            return
        if not re.fullmatch(REPO_PATTERN[provider], repo):
            example = (
                "organization/project/repository"
                if provider == "azure_devops"
                else "owner/name"
            )
            self._send_json(400, {"error": f"repo must look like {example}"})
            return
        if task_type not in TASK_TYPES:
            self._send_json(400, {"error": f"task_type must be one of {list(TASK_TYPES)}"})
            return
        if task_type == "user_story" and not user_story:
            self._send_json(400, {"error": "user_story is required"})
            return
        if task_type == "pr_check" and not pr_url.startswith(("http://", "https://")):
            self._send_json(400, {"error": "pr_url must be a full pull request URL"})
            return
        if task_type == "deps" and dep_language not in SUPPORTED_DEP_LANGUAGES:
            self._send_json(
                400,
                {
                    "error": f"dep_language must be one of {list(SUPPORTED_DEP_LANGUAGES)}"
                    " (POC supports JavaScript only)"
                },
            )
            return
        if task_type == "impact" and not user_story:
            self._send_json(
                400,
                {
                    "error": "user_story is required for impact analysis "
                    "(it carries the proposed change)"
                },
            )
            return
        if not API_KEY:
            self._send_json(500, {"error": "OPENHANDS_API_KEY is not set on the server"})
            return

        expect_pr = True
        if task_type == "user_story":
            prompt = build_prompt(repo, branch, user_story, acceptance_criteria, provider)
        elif task_type == "pr_check":
            prompt = build_pr_check_prompt(
                repo, pr_url, acceptance_criteria, provider, PROVIDER_TOKEN_ENV[provider]
            )
            expect_pr = False
        elif task_type == "deps":
            prompt = build_deps_prompt(repo, branch, dep_language, provider)
        elif task_type == "pr_patrol":
            prompt = build_pr_patrol_prompt(
                repo, branch, provider, PROVIDER_TOKEN_ENV[provider], max_prs
            )
            expect_pr = False
        else:  # impact
            prompt = build_impact_prompt(
                repo, branch, user_story, acceptance_criteria, provider
            )
            expect_pr = False
        run_id = start_run(provider, repo, branch, token, task_type, prompt, expect_pr)
        self._send_json(202, {"run_id": run_id})


def main() -> None:
    if not API_KEY:
        print(
            "WARNING: OPENHANDS_API_KEY is not set. /api/run will fail.\n"
            "         export OPENHANDS_API_KEY=... then restart.",
            file=sys.stderr,
        )
    if NIGHTLY_PATROL:
        threading.Thread(target=nightly_patrol_loop, daemon=True).start()
        print(f"Nightly PR patrol enabled: {NIGHTLY_PATROL}")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Bridge running at http://localhost:{PORT}")
    print(f"Cloud API base: {CLOUD_BASE}")
    print(
        "Login: one-time code. Codes are printed to this console"
        + (" and returned to the page (OTP_DEV_MODE=1)." if OTP_DEV_MODE else ".")
    )
    configured = ", ".join(
        f"{p}={'yes' if PROVIDER_TOKENS.get(p) else 'no'}" for p in PROVIDERS
    )
    print(f"Provider tokens from the environment: {configured}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
