# History

All work on the toolkit in date order. Each entry lists the commits, what changed, why, and how it was verified. "Live" means it was checked against the real model or the real Open WebUI install; "unit" means only the stubbed tests in `tests/`.

## 2026-11-10: Repository start, Context Trim rewrite, first extensions

**Commits:** `c9403e2`, `0b4a295`, `2784679`, `6bade7d`

- **Context Trim** (`functions/context_trim.py`) replaced an older single-file trim filter:
  - Old turns are folded into a running summary instead of being deleted.
  - The cut point stays put between trims, so Ollama's prompt cache holds.
  - Images count toward the budget, and the budget follows `num_ctx`.
- **Repository made public** so extensions can be imported by link. The history was rebuilt to remove personal details and example locations.
- **Skills moved to `skills/<name>/SKILL.md`.** The first import by folder link failed because the importer looks for a `SKILL.md` in each folder; flat files are not found. `tests/check_repo.py` now enforces the layout.
- **Added:**
  - 21 skills, 10 of them with helper scripts.
  - Tools: calculator and time, text utilities, notes, web reader, Wikipedia, Ollama status.
  - Functions: date context, output cleanup, handoff brief, second opinion.
  - The prompt set.
- **Ollama tuning** on the owner's machine:
  - Open WebUI had been sending `num_ctx` 262144 with batch 512, which read prompts at 120–170 tokens/s, so a 96k-token chat took about 9 minutes to start.
  - qwen3.6 got `num_batch 2048` and `use_mmap false` at 131072 context. Measured 2300–2850 tokens/s reading and 40–51 tokens/s writing.
  - gemma4 got `num_batch 2048` and a 65536 context.
  - The details are in [decisions.md](decisions.md).
- **Added for speed:**
  - **Cache Watch:** warns when an early change forces a full re-read.
  - **Quick Answer:** a switch that turns thinking off.
  - `ollama_bench.py` and `ollama_prewarm.py` in the ollama-tuning skill.
- **Context Trim changes:** summaries are written by the chat's own model with thinking off, reusing the chat's load options so Ollama does not reload. Added the `max_reread_seconds` cap.
- **Verified:** unit tests. The summary prompt was checked live on qwen: a 3,200-token chunk was summarised in 5 s and kept every planted fact.
- **Declined:** the owner did not want a login service that preloads the model.

## 2026-11-11: Memory, tool use, vision, security, knowledge

**Commits:** `b1e5b24`, `17bb5eb`, `e9a36aa`, `1e4d56f`, `ea1e161`

The owner asked for five things:
1. Steadier vision answers.
2. Better security work.
3. Memory saved on its own, with a separate memory per project.
4. Smoother tool and skill use.
5. Knowledge files to import.

What was built:
- **Auto Memory + memory tool:**
  - Saves lasting facts after 2 idle minutes, and immediately on `/remember`.
  - Chats in a folder get that folder's project memory.
  - The extraction rules were tightened after a live check: it saved a passing confusion, and an update used a made-up id.
- **Tool Coach:** adds short usage rules and hints naming the tools and skills that match the message.
- **Steady Vision 1.0:** sets temperature 0.2 and presence penalty 0 while an image is in recent messages.
  - Measured on qwen: agreement between repeated answers rose from 0.35–0.49 to 0.74–0.87.
  - Superseded on 2026-11-12, see below.
- **Security:** `sec_tools.py` (CVE lookup, CVSS, hash id, decoding, JWT, subnets), seven security skills and the `security-analyst` preset.
- **Knowledge:** eight reference sheets in `knowledge/`, plus `scripts/upload_knowledge.py`.
- **Context Trim 2.2:**
  - Shortens old tool results before folding turns.
  - Summaries record the work done (tools, results, failures, state), sized 1200–3000 tokens.
  - Safer calibration, and a one-time notice when Open WebUI's built-in compaction has cut the chat.
- **Constant forgetting found:** the owner reported compaction every 1–2 messages. The cause was Open WebUI's own context compaction (80k threshold, keeps 40 %), not this filter. It has to be switched off; see [open-webui-internals.md](open-webui-internals.md).
- **gemma4 raised to a 131072 context.** Measured 2146 tokens/s reading and 36.6 tokens/s writing, with VRAM full.
- **qwen kept at 131072.** A probe at 196608 left 3 GB of RAM and pushed 6 GB into swap.
- **Incident:** three model benchmarks ran at once for about an hour and made the machine unusable. Since then model tests run one at a time, short, and are cleaned up afterwards.

## 2026-11-12: Seamless memory, Context Trim 3.0, RAM wall, Web Inspector, vision fix

**Commits:** `69519eb`, `080f8c2`, `1ada6b9`

- **Chat History tool + archive:** Context Trim keeps everything it shortens or removes on disk. `tools/chat_history.py` lets the model search it and read any earlier message by number.
- **Hard freezes explained:**
  - qwen holds about 17 GB of RAM after loading.
  - On top of that, llama-server keeps saved prompt states up to 8 GB. A new one is stored whenever a request starts very differently: a side request, or a chat changed by a trim.
  - Model weights don't compress, so zram swap frees nothing.
- **Unloading guard tried and removed:** a first guard unloaded models below 2 GB free. It ejected the model mid-answer three times in 30 minutes. The owner wants a wall, not an eject.
- **Context Trim 3.0, the fix for "forgets what it did and stops mid-answer":**
  - Open WebUI 0.13 runs a filter's `request` hook, not `inlet`, on every tool round. Trim 2.x was therefore skipped inside agent loops, the prompt passed 131072 tokens, and Ollama silently dropped the oldest messages, leaving 100–300 tokens for the reply.
  - 3.0 implements `request` and `stream`, keys its state by message content, keeps the current request pinned, and asks Ollama for the context size.
  - Token estimates are content-aware: about 4 bytes per token for prose and code, about 1.5 for JSON, logs and numbers.
- **RAM wall:** `ollama_ram_wall.py` replaces the guard. It checks and plans a fixed kernel memory limit on the Ollama service that Ollama never reaches; it never unloads anything.
  - Measured: worst case 19.6 GB against a 21 GiB wall; the peak over two long runs was 19.3 GB.
- **Live checks** through a harness that imitates Open WebUI's tool loop, on qwen3.6:
  - 40 items with a forced small budget: 40/40 correct.
  - 50 items at the real 131k context with thinking on: 49/50, largest prompt 109,577 tokens, no cut-off replies.
  - Details in [testing.md](testing.md).
- **Steady Vision 1.2:** the vision model was still thinking in circles.
  - With thinking on, no sampling setting fixed it (0 of 3 answers within 2500 tokens). With thinking off it answered 2 of 2, in 2–9 s.
  - The filter now sends `think=false` while an image is in play. It shows a notice when the model's Advanced Params force thinking back on, because those win over filters.
- **Web Inspector tool + website-analysis skill + web-investigator preset.** Code run in the browser (Pyodide) has no sockets or TLS, so network work belongs in a tool, which runs on the server.
  - Custom requests with cookies kept per chat.
  - Site profile: stack, TLS certificate, security headers, how missing pages are answered.
  - Soft-404 detection, page source search and structure.

## 2026-11-30 to 2026-12-01: Consistency sweep, server audit, PC Agent

**Commits:** `9abcfc6`, `83a7583`, `955543e`, `9e1542e`, `9284edc`, `1a3002c`, `11798ca`, `6336877`, `e9540ff`, `b8d9a64`, `0b348ea`, `64b9366`, `f0c761f`

- **Repo sweep** (`9abcfc6`):
  - README tables, headers, versions and named tools all matched.
  - The security-analyst and web-investigator presets did not attach the Chat History tool that Context Trim relies on; fixed.
  - The extension-author skill now documents the `request` hook.
- **Audit of the live Open WebUI install** (no repo change):
  - 17 of the 20 functions and tools were installed (Cache Watch and Quick Answer were then added). But no model had any tool attached, so no toolkit tool had ever been called. 886 tool calls in the chat history all went to built-in tools.
  - Tools are now attached to the chat models.
  - Tool search is off: it hid tool descriptions behind a 400-character cut and added an extra hop that local models handle poorly.
  - Also fixed: an outdated Steady Vision, Think forced on in the vision models, dead connections, the missing `pip`, and knowledge search settings.
  - The embedding model was switched to a stronger one.
  - Deployment details are kept privately, outside the repo.
- **PC Agent:**
  - `functions/pc_agent.py` is a pipe that adds a "PC Agent" model to Open WebUI. `scripts/pc_agent_server.py` runs on the owner's computer.
  - Each message becomes a task for a terminal coding agent (Claude Code pointed at the local Ollama model) in a per-chat folder and session.
  - Built so tasks can be run from a phone and left unattended overnight.
- **PC Agent changes, in order:**
  - **`955543e`:** memory checks are off by default. The owner wants no gates or watchdogs that stop their own unattended work.
  - **`9e1542e` (1.1):**
    - Only messages typed in a chat reach the computer. Background calls from Auto Memory, summaries and actions would otherwise have started agent runs.
    - Tool Coach hints are stripped from tasks.
  - **`9284edc`:** `/mode read-only|edit|full` per chat, and a notice counting blocked steps. In edit mode the model had retried a blocked command about 20 times, and then made up a result.
  - **`1a3002c`:** no step limit by default; `max_turns` sets one.
  - **`11798ca`:** auto-continue when the agent stops early: an announced step it did not take, no reply, an error, or a crashed process. It is capped per message and ends after two continues without progress.
  - **`6336877`:**
    - Tasks queue instead of being refused.
    - Crash retries back off up to 10 minutes.
    - Progress means a successful step.
    - Tools that wait for a person are disabled.
    - The continue prompt points at `PROGRESS.md`.
    - The server stops its agent on shutdown.
    - Output previews are short.
  - **`e9540ff` (1.4), `b8d9a64` (1.4.1):** each collapsed section shows `Step N · Tool (exit code): command`. An exit code with no output is labelled as such, not as failed.
  - **`0b348ea` (1.5):**
    - Messages sent while a task runs reach the agent after its current step.
    - "pause" makes it wrap up and document; `/stop` ends it at once.
    - Needs Open WebUI's Message queue setting turned off.
  - **`64b9366`:** every toolkit filter skips PC Agent chats. Trimming, memory, hints, cache warnings and output cleanup were acting on agent chats where they only did harm. `tests/test_functions.py` checks every filter hook for this.
  - **`f0c761f`:** an overnight run made 1,218 tool calls, 242 of them the same blocked approach. Context compaction erased its memory of failing 13 times.
    - The server now detects repeated failures and tells the agent to stop, record them under "Failed approaches - do not retry" in `PROGRESS.md`, and pick a different approach.
    - Failures are kept per chat and added to every auto-continue.
    - The agent gets a notes nudge after 25 steps without updating its notes, and is told to re-read them after each context summary.
    - Pause wrap-up was cut from 30 steps to 8.
- **Verified:**
  - Unit tests with a fake agent.
  - A real task from the installed pipe through the agent to qwen answered correctly in 38 s.
  - Phone use was confirmed by the owner.
  - The auto-continue and stuck-detection behaviour has not yet been seen on a real overnight run.

## 2026-12-05: Qwen4

**Commits:** `f53148d`, `61a8a82`, `aa96247`

- **New model:** Qwen4-35B-A3B (an uncensored community GGUF, AD-IQ4_XS quant), added as three Ollama models: main, `-vision` and `-fast`. See [presets/qwen4.md](../presets/qwen4.md).
- **Needs Ollama 0.40.21 or later:** 0.40.19 fails with `unknown pre-tokenizer type: 'qwen4'`.
- **`use_mmap true` is required:** the 12 GB per-layer embedding table is then read from disk on demand. This is the opposite of qwen3.6's `use_mmap false`; the ollama-tuning skill notes the exception.
- **Measured:**
  - Writing: 38–40 tokens/s.
  - Warm prompt reading: about 1820 tokens/s. The first prompt after a load runs at 900–1300.
  - Load: 105 s cold, 15–25 s warm.
  - Memory peak: 19.4 GB.
  - Slower reading than qwen3.6 most likely comes from memory-mapped weights that cannot be pinned (not confirmed).
- **Thinking levels:** the chat template accepts `xhigh`, `high`, `low` and `off`. `medium`, which Open WebUI's Think control can produce, makes the template throw.
- **`-fast` means no thinking,** matching qwen3.6-fast: temperature 0.7, top_p 0.8, presence penalty 1.5. Think must be set to Off on its Open WebUI entry.
- **PC Agent moved to Qwen4.** A short agent task passed in 5 steps and 38 s.

## 2026-12-11: GPU unlock review (no change)

- **Reviewed** a popular kernel module that removes the GeForce half-rate limit on FP16/BF16/TF32 math with FP32 accumulation.
- **Not adopted.** Quantized GGUF weights run in llama.cpp's INT8 kernels, which it does not touch; only FlashAttention prompt reading gains. Reported gains for quantized llama.cpp are 0–17 %, mostly at long context. Generation speed is unchanged. Much of each model also runs on the CPU here.
- **Unquantized models are not an option either:** BF16 qwen 35B is about 70 GB and gemma 26B about 52 GB, more than 12 GB VRAM plus the RAM wall. Generation would also be about 3.5× slower even if they fitted.
- **Worth revisiting** only for FP16/BF16 work: image generation, fine-tuning, unquantized inference servers.

## 2026-12-20: Project docs

**Commits:** `7092377`

- Added `docs/`, documenting everything from the start of the project.
- Every change now updates them; see [README.md](README.md).

## 2026-12-20: Skill discovery and chat history retrieval

**Commits:** `f9553dc`

- Context Trim 3.1.0 keeps an index of oversized skill lists. The old head and tail cut retained only 61 of 155 IDs in a replay. The index kept all 155 and reduced the estimated cost from 8,443 to 4,509 tokens. Failed summaries now flag missing work and include recent archive references when available.
- Tool Coach 1.1.0 uses explicit skill IDs, shorter instructions and stronger cues for common tasks. Replaced repeated vocabulary scans with document frequency counts. A small-model test caught an extra word copied into a skill ID. Explicit call syntax passed three retests.
- Chat History 1.1.0 prioritizes exact phrases and anchors other snippets on a rare term. Previously a common word could put the matching identifier outside the snippet.
- All ten test scripts and the repository checker passed. Deployed after a backup and rehearsal. Verified stored code, settings, server health, catalog replay and archive readback. Full chat behavior remains unverified. Restored missing pip after startup reported a dependency installation failure. The requirements were already present.

## 2026-12-20: Memory relevance, reasoning and live task updates

**Commits:** `f3f4ea2`

- Auto Memory and Memory 1.1.0 rank older relevant facts ahead of unrelated recent ones, keep distinct numeric facts, recheck folder scope and invalidate corrected or deleted context. Idle updates check the visible prior text. Per-user writer locks protect concurrent saves on Linux.
- Tool Coach 1.2.0 and PC Agent ask for evidence, constraint checks, direct answers and verification before completion. PC Agent 1.6.0 shows current actions, elapsed time, errors and queued messages. Failure hooks deliver steering and retry waits can be interrupted. Stalled continuations no longer report success.
- Verified with the offline suite, an isolated Qwen4 run, a database rehearsal, stored content and settings checks, scratch memory readback and a live PC Agent status request after deployment. See testing.md for the slowdown and interrupted retest. Full live multi-step chat behavior remains unverified.

## 2026-12-25: Project audit, part 1: skills, presets and docs

**Commits:** `9b7a1d6`

- **Asked:** check that the whole project is set up correctly. Every file was reviewed, and the installed copies, the model settings and the logs were compared with the docs. No model was loaded.
- **Skill scripts fixed** (each bug reproduced first, then covered by `tests/test_skill_scripts.py`):
  - The CSV profiler read `1,234` as 1.234. It now reads one comma followed by exactly three digits as a thousands separator.
  - The log summary listed out-of-memory kills, refused connections, segfaults and names such as `ValueError` as plain info, and so named the wrong first error. It also split lines that differ only in `12ms` or `5%`.
  - The JSON diff ignored empty objects and arrays. The Python checker checked nothing for `../src` and reported success. The bash template exited 1 on `-h`. The git overview stopped early in repositories with many changed files.
- **Skill texts fixed:** "yours" and "theirs" are swapped in a rebase; `git reset --keep` instead of `--hard` for a commit on the wrong branch; the Windows block runs in PowerShell; `EXPLAIN ANALYZE` runs the query; the SSH unit is `sshd` on many systems; the memory formula does not fit Qwen3.6, Qwen4 or Gemma 4; `--measure` misses memory-mapped weights.
- **Knowledge fixed:** GenericWrite does not allow a password reset. hashcat ships `best66.rule` since version 7 and has yescrypt as mode 36100 since version 8 (checked in its repository). `rpcclient` uses port 445.
- **Presets fixed:** the security and web presets said Think: On, which overrides the Quick Answer switch; now Default. `vision.md` said sampling values on a model win over the filter; the Open WebUI 0.14.0 source shows the filter wins, and only Think is overridden.
- **Repository checker:** ignores `__pycache__`, so the documented test command works on a clean checkout. It now also flags comments, line breaks and any enclosing quote inside f-string expressions; compared with a real Python 3.11 on ten samples, all agreeing.
- **Verified:** unit only. The installed copies of the changed skills and knowledge files were updated the same day (see below).

## 2026-12-25: Project audit, part 2: context and memory

**Commits:** `c615b48`

Each defect was reproduced with a stub first and now has a regression test. Deployed the same day (see below); no real model was involved.

- **Context Trim 3.2.0:**
  - The image in the current request disappeared after one or two tool rounds, because tool messages counted toward `keep_images_in_last`. It now stays for the whole reply.
  - Hints from Tool Coach made the filter lose its cut point and summary, because the anchor message looked different on the next turn. In nine simulated 30-turn chats: 6 resets before, 0 after, and summary calls went from 34 to 15.
  - A message too long to fit was cut without an archive copy, and just far enough that every later tool round needed another summary (12 rounds, 12 summaries). It is now archived, cut to 70 % of the budget and remembered (12 rounds, 0 summaries, no cache breaks).
  - Two models in one chat overwrote each other's state: 138 summary calls in 40 turns before, 16 after. State from earlier versions is picked up.
  - With very long histories the oldest part was left out of the summary without a word. Messages are now clipped harder until everything fits, and the note says so when that is impossible.
  - Summary requests are sized for the summary model's context. Code-heavy history used to give prompts of about 41,000 tokens at a context of 32,768.
  - Requests without a chat id could share state between users. A damaged archive was overwritten. Temporary chats were written to disk.
- **Auto Memory and Memory 1.2.0:** folders such as "C++" and "C#" shared one memory, and folders with non-Latin names had none and leaked into every chat; existing entries are migrated when read. An unreadable store is never overwritten. `/remember` says when it had to shorten a text. Repeating a known fact refreshes it. The check for secrets catches "my password for home is" and no longer trips over "the token issue".
- **Cache Watch 1.1.0** also watches tool rounds, so a trim inside a long reply is no longer reported as a miss on the next message.
- **Chat History 1.1.1** accepts `#12` and answers bad numbers with an error text.
- **Known and left alone:** archives and trim state of deleted chats are never cleaned up.

## 2026-12-25: Project audit, part 3: tools, small functions and PC Agent

**Commits:** `27a1f62`

Each defect was reproduced first and has a regression test. Deployed the same day (see below).

- **PC Agent server:**
  - The prompt goes to stdin. Messages starting with `-` failed as unknown options, and very long ones could not be started.
  - A failing model server ended the task as "Done"; it is now waited out like a crash. A crash before the first reply replaced the task by "Continue the task"; now the same prompt is sent again.
  - A second message to a waiting chat replaced the first one, and a waiting task could start after it had been stopped.
  - Messages sent during a pause wrap-up or in the moment a task ends are no longer dropped.
  - An agent session that no longer exists is replaced by a fresh one; before, the chat failed until `/new`.
  - An agent that ignores the stop signal is killed after 10 seconds. A full error pipe or a leftover child process can no longer block the server. The step limit really limits, Ctrl+C ends the agent, and unexpected errors are shown in the chat.
- **Calculator & Time 1.1.0:** `comb(3000000,1500000)` stalled the server for 20 seconds. "today" included the time of day, so countdowns were a day short, and it ignored the timezone valve. Results were rounded to 12 digits. Month arithmetic could give negative days.
- **Text Utilities 1.1.0 and Web Inspector 1.1.0:** a pattern such as `(\w+\s?)+$` could stop the whole server; patterns now have five seconds. The similarity figure for longer texts was close to random (8 % to 97 % for the same size of change).
- **Web Inspector 1.1.0:** HTTPS servers that close the connection always failed. A small compressed response could fill the memory. Also fixed: the certificate valve was ignored for known hosts, `check_paths` dropped the last part of the base address, and custom credential headers followed redirects to other hosts.
- **Web Reader 1.1.0:** the private-address check could be bypassed by a name that changes between two lookups. Pages wrapped in a form came back empty, and links in menus were missing. Proxies from the environment are no longer used, because the proxy would then choose the address.
- **Smaller:** Notes never overwrites a damaged file. Second Opinion answers titles and tags with one call and keeps old drafts out of the history. Output Cleanup leaves equal table rows alone. Steady Vision no longer changes old messages. Security Tools knows yescrypt's hashcat mode, carrier-grade NAT and PowerShell's Base64. Tools accept numbers and booleans sent as text.
- **Verified:** full offline suite. Web Reader and Web Inspector against public sites. The server with the real Claude Code and a local stand-in for the model API: a prompt starting with `-`, a 200 KB prompt, an expired session and a failing backend. No model was loaded.

### Findings about the installed setup (nothing changed there)

- Every installed extension matched the repository before this audit. Three skills are older than the repository (`ollama-tuning`, `openwebui-extension-author`, `web-app-testing`).
- Open items that need a setting, a restart or a model rebuild are in [status.md](status.md).

## 2026-12-25: Deployment of the audit fixes

- **Installed:** 15 extensions, 15 skills (three of them had been out of date since before the audit) and 3 knowledge files, re-embedded with the small embedding model. The PC Agent server was restarted.
- **How:** the full test suite passed on the server's own Python 3.12. The installer ran on a complete copy of the data first. Then, with nothing running: stop, full backup, install, compare with the repository, start. A failed step would have restored the backup.
- **Verified:** every installed extension, skill and knowledge file equals the repository. Valves, switches, model entries and configuration are unchanged. The knowledge base holds the new text and none of the old. Health checks pass, the log shows no errors, and the installed pipe reaches the PC Agent server (`/status`, `/where`).
- **Not verified:** a real chat and a real agent task. No chat model was loaded.
- **For next time:** the server's own update function for a file's text keeps the original upload, and a later reindex reads that upload. Replace both.
