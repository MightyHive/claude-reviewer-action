# Claude PR Reviewer

Composite GitHub Action that reviews pull requests using the Claude API. Runs on PR open/sync, posts review comments inline on the PR.

## Usage

```yaml
# .github/workflows/claude-review.yml
name: Claude PR Review

on:
  pull_request:
    types: [opened, synchronize]

permissions:
  contents: read
  pull-requests: write

concurrency:
  group: claude-review-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: MightyHive/claude-reviewer-action@main
        with:
          anthropic_api_key: ${{ secrets.ANTHROPIC_API_KEY }}
```

## Setup

Add `ANTHROPIC_API_KEY` as a repository secret in **Settings > Secrets and variables > Actions**.

`GITHUB_TOKEN` is provided automatically by GitHub Actions.

## Inputs

| Input | Required | Default | Description |
|-------|----------|---------|-------------|
| `anthropic_api_key` | Yes | — | Anthropic API key |
| `github_token` | No | `github.token` | GitHub token for posting reviews |
| `config_path` | No | `.github/claude-review.yml` | Path to per-repo config |
| `model` | No | `claude-opus-4-6` | Claude model to use |

## Per-repo config

Each consuming repo can customize the reviewer by adding `.github/claude-review.yml`. If absent, sensible defaults are used.

```yaml
# Files to skip
ignore:
  - "*.lock"
  - "dist/**"

# Only post comments at or above this severity
min_severity: suggestion  # critical | warning | suggestion | nitpick

# Review focus areas
focus:
  - bugs
  - security
  - readability

# Team-specific rules appended to the review prompt
custom_rules: |
  - Magic numbers should be named constants
  - Use parameterized queries, no string interpolation in SQL

# Override the default system prompt
system_prompt: |
  You are a senior code reviewer...

# Language-specific rules
languages:
  python:
    custom_rules: |
      - Use type hints on all function signatures
```

## How it works

1. Fetches the PR's changed files via the GitHub API
2. Filters by ignore patterns and file size
3. Sends file contents + diffs to Claude for review
4. Runs a second consolidation pass to remove noise (respects `custom_rules`)
5. Posts surviving comments as an inline PR review
