# Testing

## The test suite

The tests are plain Python scripts with no test framework. Run them all:

```bash
export PYTHONDONTWRITEBYTECODE=1
for t in tests/test_*.py tests/check_repo.py; do python "$t" || break; done
```

- **Stubs instead of Open WebUI:** each test stubs the `open_webui` modules the extension imports, so no Open WebUI install is needed. Nothing here proves an extension works inside the real app.
- **Local test servers:** network-facing tools run against a throwaway HTTP server on localhost.
- **No real model:** no test loads a model.

| File | Covers |
|---|---|
| `check_repo.py` | Import shape:<br>• each skill folder has `SKILL.md` with a matching name and a description, and every script it mentions exists<br>• each function and tool has its metadata header and class<br>• f-strings are 3.11-safe: no backslash, comment, line break or enclosing quote inside an expression<br>• `prompts.json` has the fields the importer needs<br>• knowledge files have a title, sections and a sane size |
| `test_context_trim.py` | Context Trim against a simulator of Open WebUI 0.13's calls: `inlet` and `request` on the first request, `request` on each tool round. Includes a simulated reply of 60 tool rounds at a 40,000-token budget, large skill catalogs, summary failures, images during tool rounds, hints from other filters, oversized messages, two models in one chat, temporary chats, a damaged archive and Chat History snippet retrieval. |
| `test_functions.py` | The smaller filters, actions and pipes. Checks that every `inlet`, `request` and `outlet` skips PC Agent chats. `stream` hooks are exempt: they only read token usage. |
| `test_memory.py` | The Memory tool and Auto Memory, which share one store. Includes similar and non-Latin project names, unreadable files and temporary chats. |
| `test_coach.py` | Tool Coach hint matching, including skill IDs that differ from names. |
| `test_pc_agent.py` | The PC Agent pipe and server, with a fake agent that prints the agent's stream-json. Covered behaviours: odd and very long prompts, a failing backend, an expired session, waiting tasks, an agent that ignores signals, hang, announce-and-stop, crash, rejection, slow, blocked, mid-run messages, pause, `/stop`, stuck detection. |
| `test_web_inspector.py` | Web Inspector against a local site: login, cookies, redirects, a section that answers missing pages with 200, and TLS when `openssl` is installed. |
| `test_security.py` | Security tools and the knowledge uploader. |
| `test_tools.py` | The offline tools, plus network tools against a local server. |
| `test_calc_time.py` | Calculator & Time. |
| `test_skill_scripts.py` | The CSV, log, JSON, Python-check, bash-template and git helper scripts bundled with skills. |
| `test_ram_wall.py` | `ollama_ram_wall.py` against a fake cgroup folder. |

## Live checks against a real model

These were run by hand on the owner's machine (RTX 4070 SUPER 12 GB, 30 GB RAM). They are recorded so they don't have to be repeated.

| Date | What | Result |
|---|---|---|
| 2026-11-10 | qwen3.6 after tuning, 20k-token prompt | 2857 tokens/s reading, 51 writing, 32 s load |
| 2026-11-10 | gemma4 after tuning, 20k-token prompt | 2673 tokens/s reading, 42 writing, 24 s load |
| 2026-11-10 | Context Trim summary prompt on qwen, thinking off | 3200-token chunk in 5 s, every planted fact kept |
| 2026-11-11 | Steady Vision 1.0 sampling, repeated clothing questions | Agreement 0.35–0.49 → 0.74–0.87 |
| 2026-11-11 | gemma4 at 131072 context, 30k-token prompt | 2146 tokens/s reading, 36.6 writing, about 11.1 GB VRAM |
| 2026-11-11 | qwen3.6 at 196608 context | Same speed, but 3 GB RAM left and 6 GB swapped; rejected |
| 2026-11-12 | Context Trim 3.0 harness: 40 items, forced 36k budget | 40/40 saved, no repeated calls, 2 summaries |
| 2026-11-12 | Context Trim 3.0 harness: 50 items, 7k-token results, 131k context, thinking on | 49/50, no repeated calls, largest prompt 109,577 tokens, no truncation, early items recalled exactly |
| 2026-11-12 | Vision thinking loop, cluttered picture, 2500-token cap | Thinking on: 0/3 answers at any sampling. Thinking off: 2/2 in 2–9 s |
| 2026-11-12 | qwen tokenizer | About 4 bytes per token for prose and code, about 1.5 for JSON, logs and numbers |
| 2026-12-01 | PC Agent end to end, read-only question | Correct answer in 38 s, including a 30 s load |
| 2026-12-05 | Qwen4 IQ4_XS | 38–40 tokens/s writing, about 1820 reading warm (900–1300 right after load), 105 s cold load, 19.4 GB peak |
| 2026-12-05 | Qwen4 as the PC Agent model | Short read-only task correct in 5 steps, 38 s |

## Rules for model tests

The owner works on the same machine, and a big model fills most of its RAM and VRAM:

1. Ask before loading a chat model.
2. Before asking, report free RAM and swap.
3. Run one model test at a time: never queued, never in parallel.
4. Keep each test short (a few minutes), with a watchdog that stops it if memory runs low.
5. Afterwards, unload the model and check that no `llama-server` is left running.

Prefer the stub tests, or the small task model, whenever they can answer the question.

## 2026-12-20 skill and retrieval checks

- Replayed a 155-entry catalog in the native tool-result format with the default 8,000-token single-result limit. The original manifest was 70,266 characters. Version 3.0 retained 61 complete IDs in 30,427 characters. Version 3.1 retained 155 in 17,460 characters. Estimated costs were 8,443 and 4,509 tokens respectively. These are filter estimates, separate from backend usage.
- Small-model harness with qwen3.5:2b, thinking off, seed 42, two sample tools. The calculator and direct writing examples both kept the intended behavior with 98 fewer prompt tokens per request. A display-name hint produced an announcement and a bare ID hint led to a stray word in the ID. With explicit call syntax, the model emitted all three requested skill IDs correctly. These checks cover tool selection only. No live chat or large-model quality claim.
- The archive regression originally returned the first common word far from the requested identifier. Now exact phrases rank first. If words are separated, the excerpt targets the least frequent matching word.

## 2026-12-20 memory, progress and reduced-memory Qwen4

- The memory tests cover short numeric queries, exact terms, relevant older facts, forgetting within an active chat, folder moves, similar facts and stale or out-of-scope updates.
- The PC Agent harness covers overlapping actions, ordered messages, failure hooks, stalled continuations and cancellation. The old hang fixture did not stream anything until its sleep ended. It now yields first, and cancellation must return within three seconds while the fake command is still asleep.
- Qwen4 35B IQ4_XS in an isolated Ollama process, 10 GiB RAM limit, no process swap, mmap, 4096 context, batch 256, 256 output tokens per probe. Load 16.3 s. The low-thinking correction and arithmetic probe gave the right team and count (4.8 tokens/s). With thinking off the skill call used the exact ID (3.3 tokens/s), and the simulated send cancellation was honored (8.3 tokens/s). Only the model response was tested. No external action was performed.
- The cancellation response used 153 tokens. The revised one-sentence instruction remains unverified on Qwen4 because the watchdog interrupted the next load when system swap rose. The reduced-memory run hit its ceiling and repeatedly read weight pages. These results do not measure quality or speed at the usual 131072 context. No production model settings changed.
