---
description: Check game assets (sprites, sheets, glTF) on the dev_loop hub and look at the contact sheets
argument-hint: "<project> <path> | <files...>"
---
Check these assets with the dev_loop hub: "$ARGUMENTS". Use the hub's MCP tools (server `devloop`; if the hub is
connected under another name, use that). The hub runs the deterministic checks and renders contact sheets; you look
and judge on my account.

1. `role(name="asset-reviewer", project=<project>)` for the rule book.
2. Start: a project path → `asset_qa(action="start", project=<id>, path=<dir or file>)`; local files →
   `asset_qa(action="start", files={name: base64})` (at most 40 files, 8 MB each). Then `asset_qa(action="check",
   session=...)`.
3. Read the findings (errors, warnings) and open the contact sheet links it returns; look at every sheet yourself
   (clipping at the frame edge, wrong baseline, stray pixels, broken silhouettes, normals). Vision is a hint, never
   an automatic red: only the deterministic errors are hard.
4. Fixes only when I ask: `asset_qa(action="fix", session, script=...)` (runs without network, at most 3 rounds),
   then check again.
5. `asset_qa_save(session, outcome=clean|fixed|needs_human, needs_human=[files], note)` and
   `role_feedback(role="asset-reviewer", rule=<id>, signal=helped|harmed|missed)` per rule you used.
6. Show me: files checked, errors, warnings, what needs a human (with the sheet link), and the download if fixed.
