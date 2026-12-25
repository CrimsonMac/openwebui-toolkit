# Status

How far each extension has been checked, and what is still open. Update this with every change.

Verification levels:
- **unit:** stubbed tests in `tests/` only.
- **harness:** run against the real model through a script that imitates Open WebUI.
- **live:** seen working in the real Open WebUI or against the real model.
- **owner:** confirmed by the owner in normal use.

## Functions

| Extension | Version | Verified | Notes |
|---|---|---|---|
| Context Trim | 3.2.0 | unit, simulations | 3.1.0 is installed; 3.2.0 is not deployed yet. Server-side replay passed. Needs the built-in compaction off and the Chat History tool attached. Long real chats after 3.0 have not been reviewed. |
| Auto Memory | 1.2.0 | unit | 1.1.0 is installed. Per-folder memory needs chats in folders. |
| Tool Coach | 1.2.0 | unit, Qwen4 prompt harness | Installed. Only hints at tools that are enabled for the chat. |
| Steady Vision | 1.2.1 | unit; 1.2.0 live on qwen3.6-vision | 1.2.0 is installed. Gemma and multi-image chats untested. |
| Cache Watch | 1.1.0 | unit | 1.0.0 is installed globally. `read_tokens_per_second` should match the model (about 2000 for qwen3.6, 1800 for Qwen4). |
| Quick Answer | 1.0.0 | unit | Installed globally. |
| Date Context | 1.0.0 | unit | |
| Output Cleanup | 1.0.1 | unit | 1.0.0 is installed. |
| Handoff Brief | 1.0.0 | unit | |
| Second Opinion | 1.1.0 | unit | 1.0.0 is installed. Slow when its two models are different big models, because Ollama swaps them. |
| PC Agent (pipe) | 1.6.0 | unit, live /status | Mid-run messages need Open WebUI's Message queue setting off. |

## Tools

| Tool | Version | Verified | Notes |
|---|---|---|---|
| Calculator & Time | 1.1.0 | unit | 1.0.0 is installed and attached to the chat models. |
| Web Inspector | 1.1.0 | unit (local test server), live fetch and certificate | 1.0.0 is installed and attached. |
| Web Reader | 1.1.0 | unit, live fetch | 1.0.0 is installed and attached. |
| Chat History | 1.1.1 | unit | 1.1.0 is installed. Exact phrase ranking and snippet selection tested. Reads the archive that Context Trim writes. |
| Memory | 1.2.0 | unit | 1.1.0 is installed and attached. |
| Text Utilities | 1.1.0 | unit | 1.0.0 is installed and attached. |
| Security Tools | 1.1.0 | unit, live CVE lookup | 1.0.0 is installed and attached. |
| Notes | 1.1.0 | unit | 1.0.0 is installed. Not attached by default. |
| Wikipedia | 1.0.0 | unit, live search | Not attached by default. |
| Ollama Status | 1.0.1 | unit | 1.0.0 is installed. Not attached by default. Unloading is off by default. |

## Scripts

| Script | Verified | Notes |
|---|---|---|
| `scripts/pc_agent_server.py` | unit (fake agent), real Claude Code against a fake model API | Runs as a user service on the agent's computer; the 2026-12-25 fixes need a restart of that service. Stuck detection, notes nudges and the failure ledger have not been seen on a real overnight run. |
| `scripts/upload_knowledge.py` | unit | |
| `skills/ollama-tuning/scripts/ollama_ram_wall.py` | unit, live status check | Never unloads anything. |
| `skills/ollama-tuning/scripts/ollama_bench.py`, `ollama_prewarm.py` | live | |

## Presets

| Preset | Notes |
|---|---|
| `qwen4.md` | Measured and tested against Ollama. In-app checks after setup (thinking, Quick Answer, a tool call, an image, Fast without thinking) were left to the owner and are unconfirmed. |
| `vision.md` | Matches Steady Vision 1.2. |
| `security-analyst.md` | Its temperature choice was never benchmarked: the quiz ran with the chat settings only, and the comparison was not completed. |
| `web-investigator.md` | Matches Web Inspector 1.0. |

## Open items

- **Deployment:** the versions from the 2026-12-25 audit are in the repository but not installed: fifteen extensions, the PC Agent server, and the changed skills and knowledge files.
- **Real use since the upgrades:** no stored chat is newer than Open WebUI 0.14.0 (installed 2026-12-08), and no chat model has been loaded on Ollama 0.40.25. Speeds, memory use and the in-app behaviour of everything installed since then are unproven.
- **Qwen4 in Open WebUI:** Think is **not** Off on the Fast entry (seen in its settings on 2026-12-25), so it thinks. The other in-app checks in the preset have most likely never been run. The shorter correction prompt remains unverified.
- **Think forced on:** the main Qwen3.6 and Gemma entries have Think set to On, which overrides Quick Answer and Steady Vision. It should be Default.
- **Qwen3.6 "-fast" sampling** (0.7 / 0.8) is set only on the Open WebUI entry; the Modelfile still has the thinking values (1.0 / 0.95).
- **Stop words on Qwen4:** the main and vision models inherit `<think>` as a stop word from the published model, so a reply that writes it literally ends there. The fast variant does not.
- **Old trim archives** of deleted chats are never cleaned up.
- **PC Agent overnight run:** the new progress and correction paths plus the hardening from 2026-12-01 (stuck detection, narration rule, notes nudges, 8-step pause) have not been seen on a long real run.
- **Context Trim in real long chats:** 3.0 was verified in a harness. Nobody has yet reviewed a real long tool-heavy chat in Open WebUI for repeated work.
- **Steady Vision on Gemma** and with several images: untested.
- **Skill list size:** Context Trim 3.1 retained all 155 IDs in a catalog replay. Check actual skill selection and prompt counts in a live chat.
- **Old chat attachments** keep vectors from the previous embedding model; re-attaching re-indexes them.
- **`pip` in Open WebUI's environment** was restored again on 2026-12-20. Check it after upgrades.
- **Unused capabilities:** the Open Terminal server, folders (for per-project memory) and automations are configured or available, but unused.
