---
name: vss-generate-video-report-rag
description: "Deprecated: the LVS developer profile no longer ships the in-stack agent or its RAG config, so this skill has nothing to drive. Trigger only to redirect a frag/RAG-assisted or knowledge-enhanced video report request to vss-generate-video-report. Removed in the next release."
license: Apache-2.0
metadata:
  version: "3.3.0-rc0"
  github-url: "https://github.com/NVIDIA-AI-Blueprints/video-search-and-summarization"
  tags: "nvidia blueprint operational"
---

# VSS Generate Video Report RAG — Deprecated

> **Deprecated.** This skill is kept for one release so existing installs see
> this redirect. It will be removed in the next release.

This skill drove the in-stack VSS Agent on the LVS developer profile with its
RAG-enabled config (`config_rag.yml`). The developer profiles no longer ship the
in-stack agent or that config, so there is no deployment for this skill to drive.

## What to use instead

- For a video summary report, use
  [`vss-generate-video-report`](../vss-generate-video-report/SKILL.md). For a clip
  of 120 seconds or longer it delegates to `vss-summarize-video` (LVS).
- Enterprise RAG document grounding has no replacement in the shipped profiles. A
  deployment that still needs it must run the VSS Agent from its own config with a
  `frag_retrieval` tool; see the VSS Agent configuration docs.

## When to Use

- The user asks for a frag/RAG-assisted or knowledge-enhanced video report:
  explain the deprecation and route to `vss-generate-video-report`.

## When NOT to Use

- Any other request. Do not deploy or configure an agent for this skill.
