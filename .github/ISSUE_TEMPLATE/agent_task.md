---
name: Agent task
about: A small, well-scoped task ready for an AI coding agent
title: "chore(<scope>): <short summary>"
labels: "good first issue, help wanted"
assignees: ''
---

## Scope (exact files)

List the exact files this task may change. Do not touch any other file.

## Acceptance criterion

What must be true when the task is done, written so it can be checked.

## Verify command

The command that proves the task is done, with its expected result. Run it and paste its output into the PR description.

```bash
# example: replace with the narrow check for this task
git diff --stat <base>..HEAD
```

## Constraints

no migration, no secrets, no architectural decision

If the task needs any of these, stop and comment on the issue instead of widening the scope.
