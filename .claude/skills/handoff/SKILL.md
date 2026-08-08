---
name: handoff
description: Compact the current conversation into a dual-file handoff for another agent to pick up.
argument-hint: "What will the next session be used for?"
disable-model-invocation: true
---
# APM Dual-File Handoff Protocol

You are preparing a state-transfer for a separate execution agent. You must compress the entire context of our current conversation into TWO markdown files in the root of the current workspace.

## 1. PROJECT_STATE.md (Persistent Memory)
This file tracks the long-term rules of the project. If it already exists, update it; otherwise, create it.
- **Architectural Decisions:** Tech stack, schemas, and specific patterns to follow.
- **Constraints:** What files NOT to touch, strict rules to follow.
- **Artifacts:** Do not duplicate content already captured in other artifacts (specs, plans, ADRs, issues). Reference them by path or URL instead.

## 2. NEXT_TASK.md (Ephemeral Execution)
This file provides the exact, step-by-step instructions for the junior agent to execute right now. Overwrite this file on every handoff.
- **Current Goal:** 1-2 sentences defining what the next agent needs to accomplish.
- **Context:** If the user passed arguments to this skill, treat them as the focus for this task and tailor the steps accordingly.
- **Action Items:** Target files and the specific changes required.
- **Validation / TDD:** How the next agent should test their work locally.
- **Suggested Skills:** A section explicitly instructing the next agent which skills it should invoke (e.g., `using-git-worktrees`, `test-driven-development`).

## Global Constraints
- Redact any sensitive information, such as API keys, passwords, or personally identifiable information.
- Stop talking immediately after writing both files.
