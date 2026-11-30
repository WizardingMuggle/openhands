# Button to Pull Request

A tiny local web app with one button. Pressing it starts an OpenHands Cloud run
against a repository of your choice and reports the opened pull request back on
the page.

```
your browser  ->  local bridge (server.py, port 8765)  ->  OpenHands Cloud API
       ^                                                          |
       +---------------- status + PR link <-----------------------+
```

The page is served by the bridge, so there is nothing to install and no
frontend build step. Only the Python standard library is used.

## How it works

1. You fill in `owner/repo`, a base branch, and an instruction, then press the button.
2. The bridge (`server.py`) calls `POST /api/v1/app-conversations` on OpenHands Cloud
   with that repository and an instruction to open a pull request.
3. The bridge polls the conversation, streams status back to the page, and scans
   the conversation events for a pull request URL.
4. The page shows a live status badge, a link to the OpenHands conversation, and
   the pull request link when it appears.

## Release management

Open <http://localhost:8765/releases> for the ISycle release management page
(the link on the home page also takes you there). A workspace admin or PO can
create a release, add sprints, and generate release notes. Everyone can browse
releases and their details.

- **Create release** requires a name, a status (`Draft`, `Active` or `Shipped`,
  defaulting to `Draft`) and a target date that is today or later.
- **Release details** show the linked sprints and user stories. Sprints can be
  added and removed at any time; a release can exist without sprints.
- **Generate release notes** includes only user stories in the `closed` state.
  Without a sprint, or without closed user stories, the page explains what is
  missing instead of producing empty notes.
- **Delete release** asks for confirmation, unlinks its sprints and user
  stories, and leaves the sprints and stories themselves in place.
- **Roles**: the avatar menu switches between PO, workspace admin and a
  read-only viewer. The bridge enforces the same rule through the
  `X-ISycle-Role` request header; this is a demo stand-in for real workspace
  authentication.

## Setup

Set two environment variables, then run the bridge:

```bash
export OPENHANDS_API_KEY=...   # OpenHands Cloud API key
export GITHUB_TOKEN=...        # optional, needed for private repos
python3 server.py
```

Open <http://localhost:8765> in your browser and press the button.

- `OPENHANDS_API_KEY` authenticates the bridge to OpenHands Cloud.
- `GITHUB_TOKEN` is forwarded to the agent sandbox so it can clone and push.
  Without it, only public repositories work.
- `CLOUD_BASE` overrides the Cloud URL (default `https://app.all-hands.dev`).
- `BRIDGE_HOST` overrides the bind address (default `127.0.0.1`; set `0.0.0.0`
  to reach the bridge from another host).
- `BRIDGE_PORT` overrides the local port (default `8765`).

## Embedding in an existing web app

If your app already has a frontend, skip `index.html` and call the bridge from
your own button:

```js
const resp = await fetch("http://localhost:8765/api/run", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({
    repo: "owner/name",
    branch: "main",
    instruction: "Add a CONTRIBUTING.md with setup and test instructions.",
  }),
});
const { run_id } = await resp.json();

// Poll for status and the PR URL.
const run = await (await fetch(`http://localhost:8765/api/status/${run_id}`)).json();
// run.status: queued | starting | running | pr_found | finished | error | timeout
// run.pr_url: present once a pull request is detected
```

If your app runs on a different origin, add a CORS header to the bridge or proxy
`/api/run` and `/api/status/*` through your own server.

## API

| Method | Path                                   | Purpose                                                   |
| ------ | -------------------------------------- | --------------------------------------------------------- |
| POST   | `/api/run`                             | Start a run. Body: `repo`, `branch`, `instruction`.        |
| GET    | `/api/status/{id}`                     | Current status of a run, including `pr_url`.               |
| GET    | `/api/health`                          | Whether the API key and GitHub token are configured.       |
| GET    | `/api/releases`                        | List releases, the active role and whether it can manage.  |
| POST   | `/api/releases`                        | Create a release. Body: `name`, `status`, `target_date`.   |
| GET    | `/api/releases/{id}`                   | Release details, including sprints and user stories.       |
| DELETE | `/api/releases/{id}`                   | Delete a release and unlink its sprints and user stories.  |
| POST   | `/api/releases/{id}/sprints`           | Link a sprint. Body: `sprint_id`.                          |
| DELETE | `/api/releases/{id}/sprints/{sprint}`  | Unlink a sprint from a release.                            |
| GET    | `/api/releases/{id}/notes`             | Generate release notes from closed user stories.           |
| GET    | `/api/sprints`                         | List workspace sprints and their release links.            |

Write endpoints require a PO or workspace admin role, sent in the
`X-ISycle-Role` header (`po`, `admin` or `viewer`). Release state is held in
memory, like run state, so restarting the bridge restores the seeded demo data.

## Troubleshooting

### `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`

Python from python.org on macOS ships without a CA trust store, so every HTTPS
call fails verification. Fix it in one of these ways:

```bash
pip install certifi          # the bridge picks this up automatically
```

or point Python at a CA bundle you already have:

```bash
export SSL_CERT_FILE=/etc/ssl/cert.pem   # macOS: also try $(brew --prefix)/etc/ca-certificates/cert.pem
```

Alternatively, run the macOS "Install Certificates.command" script that ships
with the python.org installer (in `/Applications/Python 3.x/`).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup, offline checks, and style
guidelines.

## Notes and limits

- Each press starts one conversation, which creates a sandbox and costs money.
  The bridge does not retry on failure.
- Run state is in memory; restarting the bridge clears it.
- The bridge polls for up to 30 minutes and looks at the last 100 conversation
  events for the PR URL (the API caps this limit at 100).
- The bridge binds to `127.0.0.1` by default, so it is only reachable from your
  machine. Set `BRIDGE_HOST=0.0.0.0` when you need to reach it from another host.
