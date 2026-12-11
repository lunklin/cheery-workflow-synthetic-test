#!/usr/bin/env python3
"""Publish the delivery evidence commit status for GitHub Actions events."""

from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen


CONTEXT = "cheery/delivery-evidence"
TEST_STEP = "Test verified PR head"
SHA = r"[0-9a-fA-F]{40}"
WORKFLOW_DIR = ".github/workflows/"
TRIGGER_FILE = "delivery-evidence-trigger.yml"
UNVERIFIED_CI = "無法確認 CI 屬於本 PR（fork PR 不支援）"
SESSION_SEGMENT = r"[A-Za-z0-9](?:[A-Za-z0-9._~:-]|%[0-9A-Fa-f]{2})*"
PR_COMMENTS = """
query PRComments($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      comments(first: 100, after: $after) {
        nodes {
          author { login }
          body
          createdAt
          fullDatabaseId
          lastEditedAt
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


class GitHub:
    def __init__(self, server, graphql_url, repository, token):
        self.repository = f"{server}/repos/{repository}"
        self.graphql_url = graphql_url
        self.owner, self.name = repository.split("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        }

    def request(self, url, *, query=None, data=None):
        if query:
            url += "?" + urlencode(query)
        body = None if data is None else json.dumps(data).encode("utf-8")
        with urlopen(Request(url, data=body, headers=self.headers), timeout=20) as response:
            return json.load(response), response.headers.get("Link", "")

    def get(self, path, **query):
        return self.request(self.repository + path, query=query)[0]

    def pages(self, path, *, key=None, **query):
        page = 1
        while True:
            payload, links = self.request(
                self.repository + path, query={**query, "per_page": 100, "page": page}
            )
            yield from payload if key is None else payload[key]
            if 'rel="next"' not in links:
                break
            page += 1

    def pr_comments(self, number):
        cursor = None
        while True:
            payload, _ = self.request(self.graphql_url, data={
                "query": PR_COMMENTS,
                "variables": {"owner": self.owner, "repo": self.name, "number": number, "after": cursor},
            })
            if payload.get("errors"):
                raise ValueError(f"GraphQL could not read evidence for PR #{number}")
            comments = payload["data"]["repository"]["pullRequest"]["comments"]
            yield from comments["nodes"]
            page = comments["pageInfo"]
            if not page["hasNextPage"]:
                break
            next_cursor = page["endCursor"]
            if not next_cursor or next_cursor == cursor:
                raise ValueError("GitHub did not advance the PR comments cursor")
            cursor = next_cursor

    def latest_status(self, sha):
        statuses = self.pages(f"/commits/{sha}/status", key="statuses")
        return next((status for status in statuses if status["context"].casefold() == CONTEXT), None)

    def post_status(self, sha, state, reason, run_url):
        if not re.fullmatch(SHA, sha):
            raise ValueError("GitHub returned an invalid PR head SHA")
        self.request(f"{self.repository}/statuses/{sha}", data={
            "context": CONTEXT, "state": state, "description": reason[:140], "target_url": run_url,
        })


def valid_session_prefix(prefix):
    url = urlsplit(prefix)
    return (
        url.scheme == "https"
        and bool(url.hostname)
        and url.username is None
        and url.password is None
        and url.path.endswith("/")
        and not url.query
        and not url.fragment
        and not re.search(r"\s", prefix)
    )


def required_ci_config(source, publisher_file):
    workflows = json.loads(source)
    if not isinstance(workflows, dict) or not workflows:
        raise ValueError("REQUIRED_CI_JSON must list at least one workflow and its required jobs")
    for file, jobs in workflows.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", file)
            or file.casefold() in {publisher_file.casefold(), TRIGGER_FILE}
        ):
            raise ValueError(f"Invalid required workflow or delivery evidence workflow: {file}")
        if (
            not isinstance(jobs, list)
            or not jobs
            or any(not isinstance(job, str) or not job.strip() for job in jobs)
            or len(set(jobs)) != len(jobs)
        ):
            raise ValueError(f"{file} must list distinct, nonempty required job names")
    return workflows


def review_failure(comments, head, author, session_prefix):
    def review_order(comment):
        created = datetime.fromisoformat(comment["createdAt"].replace("Z", "+00:00"))
        return created, int(comment["fullDatabaseId"])

    def by_reviewer(comment):
        account = comment["author"]
        if account is None:
            return False
        login = account.get("login")
        if not isinstance(login, str) or not login:
            raise ValueError(f"Comment #{comment['fullDatabaseId']} has an author without a login")
        return login.casefold() == author.casefold()

    # The edit marker remains even if editing removed the Review: prefix.
    latest = max(
        (
            comment
            for comment in comments
            if by_reviewer(comment)
            and (comment["lastEditedAt"] is not None or comment["body"].startswith("Review:"))
        ),
        key=review_order,
        default=None,
    )
    if latest is None:
        return "找不到審查結論留言"
    if latest["lastEditedAt"] is not None:
        return f"留言 #{latest['fullDatabaseId']} 被編輯，請另貼新留言"

    lines = latest["body"].splitlines()
    verdict = re.fullmatch(rf"Review: (PASS|FAIL) ({SHA})", lines[0])
    if not verdict:
        return "最新審查結論格式錯誤"
    if len(lines) < 2 or not re.fullmatch(
        rf"Review-Session: {re.escape(session_prefix)}{SESSION_SEGMENT}(?:/{SESSION_SEGMENT})*",
        lines[1],
    ):
        return "最新審查結論缺少有效會話連結"
    if verdict[2].lower() != head.lower():
        return "最新審查結論屬於舊提交"
    if verdict[1] == "FAIL":
        return "最新審查結論為 FAIL"
    return None


def run_matches_pr(run, pr):
    head, base = pr["head"], pr["base"]
    return (
        run["event"] == "pull_request"
        and run["head_sha"] == head["sha"]
        and run["head_branch"] == head["ref"]
        and (run.get("head_repository") or {}).get("id") == base["repo"]["id"]
        and any(
            ref["number"] == pr["number"]
            and ref["base"]["repo"]["id"] == base["repo"]["id"]
            and ref["base"]["ref"] == base["ref"]
            for ref in (run.get("pull_requests") or [])
        )
    )


def completed_success(item):
    return item["status"] == "completed" and item["conclusion"] == "success"


def run_signature(run):
    return run["id"], run["run_attempt"], run["status"], run["conclusion"]


class DeliveryCheck:
    def __init__(self, api, default_branch, author, session_prefix, required_ci, run_url):
        self.api = api
        self.default_branch = default_branch
        self.author = author
        self.session_prefix = session_prefix
        self.required_ci = required_ci
        self.run_url = run_url

    def workflow_blob(self, path, ref):
        try:
            result = self.api.get(f"/contents/{path}", ref=ref)
        except HTTPError as error:
            if error.code == 404:
                return None
            raise
        return result["sha"] if isinstance(result, dict) and result["type"] == "file" else None

    def ci_runs(self, file, head):
        return self.api.pages(f"/actions/workflows/{quote(file, safe='')}/runs",
                              key="workflow_runs", head_sha=head)

    def ci_failure(self, pr, verified):
        head = pr["head"]["sha"]
        for file, required_jobs in self.required_ci.items():
            path = WORKFLOW_DIR + file
            base_blob = self.workflow_blob(path, self.default_branch)
            if not base_blob or self.workflow_blob(path, head) != base_blob:
                return f"{file} 與預設分支版本不同或缺檔，請 Lead 核對"

            runs = list(self.ci_runs(file, head))
            if not runs:
                return f"{file} 缺少當前提交的 CI 執行"
            if len(runs) != 1:
                return "同一提交有多次必要 CI 執行，首版不支援，請推一個新提交"
            run, = runs
            if not run_matches_pr(run, pr):
                return UNVERIFIED_CI
            if not completed_success(run):
                result = run["conclusion"] or run["status"]
                return f"{file} CI 未成功（{result}）"

            jobs = list(self.api.pages(
                f"/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs",
                key="jobs",
            ))
            for name in required_jobs:
                matches = [job for job in jobs if job["name"] == name]
                if len(matches) != 1:
                    return f"{file} 缺少唯一的必要工作 {name}"
                job = matches[0]
                if not completed_success(job):
                    result = job["conclusion"] or job["status"]
                    return f"{file} 的 {name} 未成功（{result}）"
                steps = [step for step in job["steps"] if step["name"] == TEST_STEP]
                if len(steps) != 1 or not completed_success(steps[0]):
                    return f"{file} 的 {name} 未通過 {TEST_STEP}"
            verified[file] = run_signature(run)
        return None

    def evaluate(self, pr, shared, verified):
        if shared:
            return "failure", "同一提交有多張開啟中的 PR"
        if (pr["head"].get("repo") or {}).get("id") != pr["base"]["repo"]["id"]:
            return "failure", UNVERIFIED_CI
        comments = self.api.pr_comments(pr["number"])
        reason = review_failure(comments, pr["head"]["sha"], self.author, self.session_prefix)
        if not reason:
            reason = self.ci_failure(pr, verified)
        return ("failure", reason) if reason else ("success", "當前提交的審查與必要 CI 均通過")

    def publish_current(self, number, sha, state, reason, verified=None):
        current = self.api.get(f"/pulls/{number}")
        if (current["state"], current["head"]["sha"], current["base"]["ref"]) != (
            "open", sha, self.default_branch,
        ):
            print(f"PR #{number} changed while checking {sha}; no status published.")
            return False
        latest = self.api.latest_status(sha) if state != "error" else None
        if state == "success" and any(
            [run_signature(run) for run in self.ci_runs(file, sha)] != [signature]
            for file, signature in verified.items()
        ):
            state, reason = "failure", "CI 執行已變更，等待下次判定"
        action = "Unchanged"
        if not latest or (latest["state"], latest["description"]) != (state, reason[:140]):
            self.api.post_status(sha, state, reason, self.run_url)
            action = "Published"
        print(f"{action} PR #{number} {sha}: {state} — {reason}")
        return True

    def publish(self, event_name, event):
        if event_name == "issue_comment" and not event["issue"].get("pull_request"):
            return 0

        open_prs = list(self.api.pages("/pulls", state="open"))
        head_counts = Counter(pr["head"]["sha"] for pr in open_prs)
        published = set()
        failed = False
        for pr in open_prs:
            sha, number = pr["head"]["sha"], pr["number"]
            if pr["base"]["ref"] != self.default_branch or sha in published:
                continue
            try:
                verified = {}
                state, reason = self.evaluate(pr, head_counts[sha] > 1, verified)
                current = self.publish_current(number, sha, state, reason, verified)
            except Exception as error:
                failed = True
                print(f"PR #{number} {sha}: {type(error).__name__}: {error}", file=sys.stderr)
                try:
                    current = self.publish_current(number, sha, "error", "交付證據處理失敗，請查看 Actions 紀錄")
                except Exception as publish_error:
                    print(f"PR #{number} {sha}: could not publish error status: {publish_error}", file=sys.stderr)
                    continue
            if current:
                published.add(sha)
        return int(failed)


def main():
    env = os.environ
    repository = env["GITHUB_REPOSITORY"]
    api = GitHub(env["GITHUB_API_URL"], env["GITHUB_GRAPHQL_URL"], repository, env["GITHUB_TOKEN"])
    publisher_file = env["GITHUB_WORKFLOW_REF"].split("@", 1)[0].rsplit("/", 1)[-1]
    required_ci = required_ci_config(env["REQUIRED_CI_JSON"], publisher_file)
    prefix = env["REVIEW_SESSION_PREFIX"]
    author = env["REVIEW_COMMENT_AUTHOR"]
    if not author.strip() or not valid_session_prefix(prefix):
        raise ValueError("Set REVIEW_COMMENT_AUTHOR and a valid HTTPS REVIEW_SESSION_PREFIX")
    run_url = f"{env['GITHUB_SERVER_URL']}/{repository}/actions/runs/{env['GITHUB_RUN_ID']}"
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    return DeliveryCheck(
        api, event["repository"]["default_branch"], author, prefix, required_ci, run_url
    ).publish(env["GITHUB_EVENT_NAME"], event)


if __name__ == "__main__":
    sys.exit(main())
