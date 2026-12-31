#!/usr/bin/env python3
"""Upload new and changed files of a staged directory to a Gemini Notebook.

The preview API cannot delete or replace sources, so superseded and deleted
files are only reported as [MANUAL DELETE NEEDED]. Standard library only.
"""

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

API_HOST = "https://notebook.googleapis.com"
ENDPOINT_RE = re.compile(
    rf"^{re.escape(API_HOST)}/upload/v1/(notebooks/[A-Za-z0-9_-]+)/sources:upload(\?uploadType=multipart)?$"
)
ALLOWED_EXTS = {
    ".md": "text/markdown",
    ".mdx": "text/markdown",
    ".rst": "text/plain",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
EXCLUDED_DIRS = {
    ".git",
    ".github",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "coverage",
    "secrets",
}
SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*secret*",
    "*credential*",
    "*token*",
    "*password*",
    "*private*",
)


def scan(root, prefix):
    """Return {display_name: (path, sha256)} for every file that may be synced."""
    files = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in EXCLUDED_DIRS)
        for filename in sorted(filenames):
            path = pathlib.Path(dirpath, filename)
            relative = path.relative_to(root).as_posix()
            lower = filename.lower()
            if path.is_symlink() or path.suffix.lower() not in ALLOWED_EXTS:
                continue
            if any(fnmatch.fnmatchcase(lower, p) for p in SECRET_PATTERNS):
                print(f"[SKIPPED secret-like name] {relative}")
                continue
            data = path.read_bytes()
            if not data.strip():
                print(f"[SKIPPED empty] {relative}")
                continue
            files[prefix + relative] = (path, hashlib.sha256(data).hexdigest())
    return files


class Client:
    def __init__(self, notebook, token, project):
        self.notebook = notebook
        self.headers = {"Authorization": f"Bearer {token}"}
        if project:
            self.headers["x-goog-user-project"] = project

    def request(self, url, data=None, content_type=None):
        headers = dict(self.headers)
        if content_type:
            headers["Content-Type"] = content_type
        # Only 429 is retried: after a timeout or 5xx the upload may have
        # succeeded, and a duplicate source cannot be deleted through the API.
        for attempt in range(5):
            try:
                req = urllib.request.Request(url, data=data, headers=headers)
                with urllib.request.urlopen(req, timeout=120) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code == 429 and attempt < 4:
                    time.sleep(
                        min(
                            int(error.headers.get("Retry-After") or 30 * (attempt + 1)),
                            120,
                        )
                    )
                    continue
                detail = error.read().decode("utf-8", "replace")[:500]
                raise RuntimeError(f"HTTP {error.code}: {detail}") from None

    def list_sources(self):
        sources, page = [], ""
        while True:
            url = f"{API_HOST}/v1/{self.notebook}/sources?pageSize=100"
            if page:
                url += f"&pageToken={urllib.parse.quote(page)}"
            body = self.request(url)
            sources += body.get("sources", [])
            page = body.get("nextPageToken", "")
            if not page:
                return sources

    def upload(self, display_name, path):
        boundary = uuid.uuid4().hex
        metadata = json.dumps({"source": {"displayName": display_name}})
        body = b"".join(
            [
                f"--{boundary}\r\nContent-Type: application/json\r\n\r\n{metadata}\r\n".encode(),
                f"--{boundary}\r\nContent-Type: {ALLOWED_EXTS[path.suffix.lower()]}\r\n\r\n".encode(),
                path.read_bytes(),
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        url = (
            f"{API_HOST}/upload/v1/{self.notebook}/sources:upload?uploadType=multipart"
        )
        result = self.request(url, body, f"multipart/related; boundary={boundary}")
        return result["source"]["name"]


def load_state(path, notebook):
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    if state.get("notebook") != notebook:
        state = {"notebook": notebook, "files": {}, "stale": {}}
    return state


def save_state(path, state):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True))
    temp.replace(path)


def wait_until_processed(client, names, timeout=300):
    """Return the subset of source names that the service reports as FAILED."""
    deadline = time.monotonic() + timeout
    while True:
        states = {s["name"]: s.get("state") for s in client.list_sources()}
        pending = [n for n in names if states.get(n) == "PROCESSING"]
        if not pending or time.monotonic() > deadline:
            for name in pending:
                print(f"[WARNING] still processing: {name}")
            return {n for n in names if states.get(n) == "FAILED"}
        time.sleep(10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, type=pathlib.Path)
    parser.add_argument(
        "--state", type=pathlib.Path, default=pathlib.Path(".nlm_sync_state.json")
    )
    parser.add_argument("--prefix", default="mcph/")
    parser.add_argument("--sleep", type=float, default=3.1)
    parser.add_argument(
        "--max-sources", type=int, default=50, help="source limit of your plan"
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.dir.is_dir():
        sys.exit(f"Not a directory: {args.dir}")
    files = scan(args.dir, args.prefix)
    if not files:
        sys.exit("No files to sync; refusing to report every source as deleted.")

    if args.dry_run:
        for name in files:
            print(f"[CANDIDATE] {name}")
        print(f"{len(files)} candidate files. Nothing was uploaded.")
        return

    match = ENDPOINT_RE.match(os.environ.get("NOTEBOOKLM_UPLOAD_ENDPOINT", ""))
    if not match:
        sys.exit(
            f"NOTEBOOKLM_UPLOAD_ENDPOINT must be {API_HOST}/upload/v1/notebooks/<id>/sources:upload"
        )
    token = os.environ.get("NOTEBOOK_ACCESS_TOKEN")
    if not token:
        sys.exit("NOTEBOOK_ACCESS_TOKEN is not set")
    notebook = match.group(1)
    client = Client(notebook, token, os.environ.get("GCLOUD_PROJECT_ID"))

    state = load_state(args.state, notebook)
    known, stale = state["files"], state["stale"]
    remote = client.list_sources()
    remote_names = {s["name"] for s in remote}
    by_display = {
        s.get("displayName"): s["name"] for s in remote if s.get("state") != "FAILED"
    }

    for name, (_, digest) in files.items():
        # Lost ledger (Actions caches expire): adopt the existing source
        # instead of creating duplicates that cannot be removed automatically.
        if name not in known and name in by_display:
            print(f"[ADOPTED, may be outdated] {name}")
            known[name] = {"sha256": digest, "source": by_display[name]}

    changed = [n for n, (_, d) in files.items() if known.get(n, {}).get("sha256") != d]
    total = len(remote) + len(changed)
    if total > args.max_sources:
        print(
            f"::warning::This run needs {total} sources, above the limit of {args.max_sources}. "
            "Delete superseded sources in the notebook."
        )

    uploaded, errors = {}, []
    for index, name in enumerate(changed):
        if index:
            time.sleep(args.sleep)
        path, digest = files[name]
        try:
            source = client.upload(name, path)
        except (RuntimeError, OSError, KeyError, ValueError) as error:
            print(f"[FAILED] {name}: {error}")
            errors.append(name)
            continue
        if name in known:
            stale[known[name]["source"]] = name
        known[name] = {
            "sha256": digest,
            "source": source,
            "uploaded_at": datetime.datetime.now(datetime.UTC).isoformat(),
        }
        uploaded[source] = name
        save_state(args.state, state)
        print(f"[UPLOADED] {name}")

    if uploaded:
        for source in wait_until_processed(client, list(uploaded)):
            name = uploaded[source]
            print(f"[FAILED processing] {name}")
            errors.append(name)
            stale[source] = name
            known.pop(name, None)

    for name in sorted(set(known) - set(files)):
        stale[known.pop(name)["source"]] = name
    for source, name in sorted(stale.items(), key=lambda item: item[1]):
        if source in remote_names or source in uploaded:
            why = "superseded or failed copy" if name in files else "file deleted"
            print(f"[MANUAL DELETE NEEDED] {name} ({why}, {source.rsplit('/', 1)[-1]})")
        else:
            del stale[source]
    save_state(args.state, state)

    print(
        f"{len(uploaded)} uploaded, {len(files) - len(changed)} unchanged, {len(errors)} failed."
    )
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
