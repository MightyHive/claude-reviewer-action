"""Claude PR Reviewer — automated code review via GitHub Actions."""

import json
import os
import re
import sys
import time
import traceback
from pathlib import Path, PurePath

import requests
import yaml

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-4-6")
MAX_CONTEXT_CHARS = 150_000  # conservative limit for batching files

SEVERITY_LEVELS = ["nitpick", "suggestion", "warning", "critical"]
SEVERITY_LABELS = {
    "critical": ":rotating_light: **Critical**",
    "warning": ":warning: **Warning**",
    "suggestion": ":bulb: **Suggestion**",
    "nitpick": ":mag: **Nitpick**",
}

DEFAULT_SYSTEM_PROMPT = "You are a code reviewer. Review the diff and return a JSON array of issues."

DEFAULT_CONFIG = {
    "ignore": [],
    "max_file_lines": 1000,
    "min_severity": "suggestion",
    "focus": ["bugs", "security", "performance", "style"],
    "custom_rules": "",
    "languages": {},
    "system_prompt": DEFAULT_SYSTEM_PROMPT,
}


def load_config() -> dict:
    config = dict(DEFAULT_CONFIG)
    config_path = os.environ.get("CONFIG_PATH", ".github/claude-review.yml")
    try:
        with Path(config_path).open(encoding="utf-8") as f:
            user_config = yaml.safe_load(f) or {}
        config.update(user_config)
    except FileNotFoundError:
        print(f"No {config_path} found, using defaults.")
    return config


def github_headers() -> dict:
    return {
        "Authorization": f"token {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github.v3+json",
    }


def anthropic_headers() -> dict:
    return {
        "x-api-key": os.environ["ANTHROPIC_API_KEY"],
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }


def check_rate_limit(response: requests.Response) -> None:
    remaining = response.headers.get("X-RateLimit-Remaining")
    if remaining is not None and int(remaining) < 10:
        reset_at = int(response.headers.get("X-RateLimit-Reset", 0))
        wait = max(reset_at - int(time.time()), 1)
        print(f"Rate limit low ({remaining} remaining), sleeping {wait}s...")
        time.sleep(wait)


def fetch_pr_files(repo: str, pr_number: str) -> list[dict]:
    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/files"
    files = []
    page = 1
    while True:
        resp = requests.get(url, headers=github_headers(), params={"per_page": 100, "page": page})
        resp.raise_for_status()
        check_rate_limit(resp)
        batch = resp.json()
        if not batch:
            break
        files.extend(batch)
        page += 1
    return files


def should_ignore(filename: str, ignore_patterns: list[str]) -> bool:
    path = PurePath(filename)
    for pattern in ignore_patterns:
        if path.match(pattern):
            return True
    return False


def read_file_content(path: str) -> str | None:
    """Read file content from the local checkout (actions/checkout@v4)."""
    try:
        return Path(path).read_text(errors="replace")
    except (FileNotFoundError, IsADirectoryError):
        print(f"Warning: could not read {path}")
        return None


def get_file_extension(filename: str) -> str:
    suffix = PurePath(filename).suffix
    return suffix.lstrip(".") if suffix else ""


def build_system_prompt(config: dict, languages: set[str]) -> str:
    system = config.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
    parts = [system.strip()]

    global_rules = config.get("custom_rules", "")
    if global_rules and global_rules.strip():
        parts.append(f"\nAdditional team rules:\n{global_rules.strip()}")

    lang_configs = config.get("languages", {}) or {}
    for lang in sorted(languages):
        lang_config = lang_configs.get(lang, {})
        if lang_config and lang_config.get("custom_rules"):
            parts.append(f"\nRules for {lang} files:\n{lang_config['custom_rules'].strip()}")

    focus = config.get("focus", [])
    if focus:
        parts.append(f"\nFocus areas: {', '.join(focus)}")

    return "\n".join(parts)


def build_file_prompt(file_data: dict) -> str:
    lines = []
    lines.append(f"## File: {file_data['filename']}")
    lines.append(f"\n### Full file content:\n```\n{file_data['content']}\n```")
    if file_data.get("patch"):
        lines.append(f"\n### Diff (changes in this PR):\n```diff\n{file_data['patch']}\n```")
    return "\n".join(lines)


def batch_files(files: list[dict]) -> list[list[dict]]:
    """Group files into batches that fit within context limits."""
    batches = []
    current_batch = []
    current_size = 0

    for f in files:
        file_size = len(f.get("content", "")) + len(f.get("patch", ""))
        # If a single file is very large, send it alone
        if file_size > MAX_CONTEXT_CHARS:
            if current_batch:
                batches.append(current_batch)
                current_batch = []
                current_size = 0
            batches.append([f])
            continue
        if current_size + file_size > MAX_CONTEXT_CHARS:
            batches.append(current_batch)
            current_batch = []
            current_size = 0
        current_batch.append(f)
        current_size += file_size

    if current_batch:
        batches.append(current_batch)
    return batches


def call_claude(system_prompt: str, user_content: str) -> list[dict]:
    payload = {
        "model": CLAUDE_MODEL,
        "max_tokens": 16384,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_content}],
    }

    resp = None
    last_error = None
    for attempt in range(3):
        if attempt > 0:
            wait = 2**attempt
            print(f"Retrying Claude API call in {wait}s (attempt {attempt + 1}/3)...")
            time.sleep(wait)
        try:
            resp = requests.post(
                ANTHROPIC_API_URL,
                headers=anthropic_headers(),
                json=payload,
                timeout=120,
            )
            resp.raise_for_status()
            data = resp.json()
            content = data.get("content") or []
            if not content or "text" not in content[0]:
                raise ValueError(f"Unexpected Claude response shape: {str(data)[:200]}")
            text = content[0]["text"]
        except requests.exceptions.HTTPError as e:
            if resp is not None and resp.status_code < 500 and resp.status_code != 429:
                raise  # don't retry client errors (except 429 rate limit)
            last_error = e
            print(f"Claude API error (attempt {attempt + 1}): {e}")
            continue
        except ValueError as e:
            last_error = e
            print(f"Claude API error (attempt {attempt + 1}): {e}")
            continue

        # Parse outside retry loop — malformed JSON won't fix itself on retry
        return parse_json_response(text)

    if last_error is not None:
        raise last_error
    raise RuntimeError("Claude API call failed after retries with no specific error captured.")


def parse_json_response(text: str) -> list[dict]:
    """Parse JSON from Claude's response, handling markdown fences."""
    text = text.strip()

    def _try_parse(s: str) -> list[dict] | None:
        try:
            result = json.loads(s)
        except json.JSONDecodeError:
            return None
        if not isinstance(result, list):
            return None
        return result

    # Try raw text
    parsed = _try_parse(text)
    if parsed is not None:
        return parsed

    # Try extracting from markdown code fences
    match = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL)
    if match:
        parsed = _try_parse(match.group(1).strip())
        if parsed is not None:
            return parsed

    # Handle truncated fences or just strip the opening fence
    stripped = re.sub(r"^```(?:json)?\s*\n?", "", text).rstrip("`").strip()
    if stripped:
        parsed = _try_parse(stripped)
        if parsed is not None:
            return parsed

    raise ValueError(f"Could not parse JSON from Claude response: {text[:200]}...")


CONSOLIDATION_PROMPT = """\
You are a senior code review editor. You receive a list of review comments \
from an automated reviewer. Your job is to aggressively filter them down to \
only the comments worth a human's attention.

For each comment, ask: "Would a senior engineer read this and immediately \
know what to change and why?" If the answer is no, cut it.

CUT any comment that:
- Is theoretical ("could be None if...", "if the loop somehow..."). If it \
requires inventing an unlikely scenario, it's not a real bug.
- Contradicts itself or walks back its own reasoning ("actually this is fine", \
"on closer inspection").
- Flags something it's unsure about. If the comment hedges with "does not \
appear to be", "may not be valid", or "verify whether", the reviewer is \
guessing — cut it.
- Is an observation without a concrete fix ("this is a known bottleneck", \
"this is fragile").
- Suggests refactoring that is subjective (function length, code organization) \
rather than fixing a real problem.
- Repeats the same concern as another comment in the list, even if worded \
differently. Keep only the best-worded one.
- Flags model identifiers, API parameters, or library behavior the reviewer \
cannot verify. LLMs hallucinate API details — when in doubt, cut.

KEEP any comment that:
- Identifies a real bug that will cause incorrect behavior in production.
- Identifies a security vulnerability with a concrete exploit path.
- Has a specific, actionable fix the developer can apply right now.
- Flags a clear violation of the project rules provided in the original review.

Return ONLY the filtered JSON array. Same schema as the input. No markdown, \
no backticks, no preamble. If nothing survives filtering, return [].
"""


def build_consolidation_prompt(config: dict) -> str:
    """Build the consolidation prompt, injecting custom rules so they aren't filtered out."""
    prompt = CONSOLIDATION_PROMPT
    custom_rules = config.get("custom_rules", "")
    if custom_rules and custom_rules.strip():
        prompt += (
            "\n\nIMPORTANT — the team has defined these custom rules. Comments that "
            "flag a violation of these rules MUST be kept, even if they look like "
            "subjective refactoring suggestions:\n" + custom_rules.strip()
        )
    return prompt


def consolidate_comments(comments: list[dict], config: dict) -> list[dict]:
    """Send comments through a second Claude pass to remove noise."""
    if not comments:
        return comments

    prompt = build_consolidation_prompt(config)
    user_content = json.dumps(comments, indent=2)
    print(f"Consolidating {len(comments)} comments...")
    result = call_claude(prompt, user_content)
    print(f"Consolidated to {len(result)} comments.")
    return result


def filter_by_severity(comments: list[dict], min_severity: str) -> list[dict]:
    severity_index = {s: i for i, s in enumerate(SEVERITY_LEVELS)}
    threshold = severity_index.get(min_severity, 1)
    return [c for c in comments if severity_index.get(c.get("severity", "suggestion"), 1) >= threshold]


def get_comment_body(comment: dict) -> str:
    """Extract the comment text, trying common key names Claude might use."""
    for key in ("body", "message", "description", "comment", "text", "explanation"):
        val = comment.get(key, "")
        if val and isinstance(val, str) and val.strip():
            return val.strip()
    return "(No description provided)"


def format_comment_body(comment: dict) -> str:
    severity = comment.get("severity", "suggestion")
    category = comment.get("category", "")
    label = SEVERITY_LABELS.get(severity, ":bulb: **Suggestion**")
    body = get_comment_body(comment)
    tag = f" [{category}]" if category else ""
    result = f"{label}{tag}: {body}"

    suggestion = comment.get("suggestion")
    if suggestion and isinstance(suggestion, str) and suggestion.strip():
        result += f"\n\n```suggestion\n{suggestion}\n```"

    return result


def _format_comment_for_body(comment: dict) -> str:
    """Format a single comment as a bullet point for the review body."""
    location = f"`{comment.get('file', '?')}` line {comment.get('line', '?')}"
    return f"- {location}: {format_comment_body(comment)}"


def _build_body_only_payload(head_sha: str, comments: list[dict]) -> dict:
    """Build a review payload with all comments in the body (no inline comments)."""
    if not comments:
        return {
            "commit_id": head_sha,
            "body": "\u2705 No issues found \u2014 LGTM!",
            "event": "COMMENT",
            "comments": [],
        }

    lines = [f"Claude reviewed this PR and found {len(comments)} issue(s).\n"]
    for c in comments:
        lines.append(_format_comment_for_body(c))

    return {
        "commit_id": head_sha,
        "body": "\n".join(lines),
        "event": "COMMENT",
        "comments": [],
    }


def post_review(repo: str, pr_number: str, comments: list[dict], head_sha: str) -> None:
    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews"

    if not comments:
        payload = _build_body_only_payload(head_sha, comments)
    else:
        review_comments = []
        body_comments = []
        for c in comments:
            line = c.get("line")
            file_path = c.get("file", "")
            # Comments without a valid file/line can't be posted inline.
            if not isinstance(line, int) or line < 1 or not file_path:
                body_comments.append(c)
            else:
                review_comment = {
                    "path": file_path,
                    "line": line,
                    "side": "RIGHT",
                    "body": format_comment_body(c),
                }
                start_line = c.get("start_line")
                if isinstance(start_line, int) and 0 < start_line <= line:
                    review_comment["start_line"] = start_line
                    review_comment["start_side"] = "RIGHT"
                review_comments.append(review_comment)

        body_parts = [f"Claude reviewed this PR and found {len(comments)} issue(s)."]
        if body_comments:
            body_parts.append("")
            body_parts.append("**Additional comments (could not attach inline):**")
            for c in body_comments:
                body_parts.append(_format_comment_for_body(c))

        payload = {
            "commit_id": head_sha,
            "body": "\n".join(body_parts),
            "event": "COMMENT",
            "comments": review_comments,
        }

    resp = requests.post(url, headers=github_headers(), json=payload)

    # If inline comments reference lines outside the diff, GitHub returns 422.
    # Fall back to posting everything in the review body instead.
    if resp.status_code == 422 and comments:
        print(f"Inline review got 422 ({resp.text}), retrying with body-only comments...")
        payload = _build_body_only_payload(head_sha, comments)
        resp = requests.post(url, headers=github_headers(), json=payload)

    resp.raise_for_status()
    print(f"Posted review with {len(comments)} comment(s).")


def post_error_review(repo: str, pr_number: str, error: str, head_sha: str | None = None) -> None:
    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews"
    payload = {
        "body": f"\u26a0\ufe0f Claude review failed: {error}",
        "event": "COMMENT",
        "comments": [],
    }
    if head_sha:
        payload["commit_id"] = head_sha
    try:
        resp = requests.post(url, headers=github_headers(), json=payload)
        resp.raise_for_status()
    except Exception as e:
        print(f"Failed to post error review: {e}")


def main() -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("Error: ANTHROPIC_API_KEY not set. Add it to repo Settings \u2192 Secrets \u2192 Actions.")
        sys.exit(1)

    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]

    print(f"Reviewing PR #{pr_number} in {repo}...")

    config = load_config()

    # Fetch PR files
    pr_files = fetch_pr_files(repo, pr_number)
    print(f"PR has {len(pr_files)} changed file(s).")

    # Get head SHA from the first file's contents_url or fetch PR details
    pr_resp = requests.get(
        f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
        headers=github_headers(),
    )
    pr_resp.raise_for_status()
    head_sha = pr_resp.json()["head"]["sha"]

    # Filter files
    ignore_patterns = config.get("ignore", [])
    max_lines = config.get("max_file_lines", 1000)
    reviewable_files = []

    for f in pr_files:
        filename = f["filename"]
        if f.get("status") == "removed":
            continue
        if should_ignore(filename, ignore_patterns):
            print(f"Skipping (ignored): {filename}")
            continue
        if not f.get("patch"):
            print(f"Skipping (no patch/binary): {filename}")
            continue

        content = read_file_content(filename)
        if content is None:
            continue

        line_count = content.count("\n") + 1
        if line_count > max_lines:
            print(f"Skipping (too large, {line_count} lines): {filename}")
            continue

        reviewable_files.append(
            {
                "filename": filename,
                "content": content,
                "patch": f.get("patch", ""),
            }
        )

    print(f"{len(reviewable_files)} file(s) to review.")

    if not reviewable_files:
        post_review(repo, pr_number, [], head_sha)
        return

    # Determine languages present
    ext_to_lang = {
        "py": "python",
        "ts": "typescript",
        "tsx": "typescript",
        "js": "javascript",
        "jsx": "javascript",
        "go": "go",
        "rs": "rust",
        "java": "java",
        "rb": "ruby",
        "html": "html",
    }
    languages = set()
    for f in reviewable_files:
        ext = get_file_extension(f["filename"])
        if ext in ext_to_lang:
            languages.add(ext_to_lang[ext])

    system_prompt = build_system_prompt(config, languages)

    # Batch and review
    batches = batch_files(reviewable_files)
    all_comments = []

    for i, batch in enumerate(batches):
        print(f"Reviewing batch {i + 1}/{len(batches)} ({len(batch)} file(s))...")
        file_prompts = [build_file_prompt(f) for f in batch]
        user_content = (
            "Review the following files from a pull request. "
            "Return a JSON array of issues. Each object must have exactly "
            'these keys: "file", "line", "severity", "category", "body".\n\n' + "\n\n---\n\n".join(file_prompts)
        )

        comments = call_claude(system_prompt, user_content)
        all_comments.extend(comments)

        if i < len(batches) - 1:
            time.sleep(1)

    # Filter by severity
    min_severity = config.get("min_severity", "suggestion")
    if min_severity in SEVERITY_LEVELS:
        all_comments = filter_by_severity(all_comments, min_severity)

    # Second pass: consolidate and remove noise
    all_comments = consolidate_comments(all_comments, config)

    print(f"Total comments after filtering: {len(all_comments)}")
    post_review(repo, pr_number, all_comments, head_sha)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Fatal error: {e}")
        traceback.print_exc()
        try:
            repo = os.environ.get("GITHUB_REPOSITORY", "")
            pr_number = os.environ.get("PR_NUMBER", "")
            if repo and pr_number:
                safe_error = f"{type(e).__name__}: {str(e)[:200]}"
                post_error_review(repo, pr_number, safe_error)
        except Exception as post_err:
            print(f"Could not post error review: {post_err}")
