# Decisions

Rules the code and setup depend on, with the reason for each. Change one only on purpose, and record the change here.

## Repository

1. **One self-contained file per extension.** Each one is pasted or imported into Open WebUI on its own, so there are no shared helper modules. Use only the standard library and pydantic unless there is a strong reason.
2. **Skills live in `skills/<name>/SKILL.md`,** with optional `scripts/` beside them. Open WebUI's importer only finds that layout; flat `.md` files failed to import. `tests/check_repo.py` enforces it.
3. **Python 3.11-safe f-strings:** no backslashes or reused quotes inside f-string expressions. Open WebUI may run on 3.11, and `check_repo.py` flags them.
4. **Skills and tool docstrings are short, concrete and explicit,** because small local models read them. Long or vague text gets ignored or misread.
5. **Public repo, one author:** no personal or machine-specific details in tracked files, and no attribution lines.

## Context and memory

6. **Context Trim summarises; it never just deletes.** Removed content is also archived on disk and reachable through the Chat History tool. A model that cannot see what it did earlier repeats work and loops.
7. **The cut point stays fixed between trims.** Moving the window every turn changes the start of the prompt, which forces Ollama to re-read the whole chat.
8. **Trim on every tool round (`request` hook), not only on `inlet`.** Open WebUI runs only `request` on tool rounds. Without it a long agent turn overflows `num_ctx`, and Ollama silently drops the oldest messages.
9. **Shorten old tool results before folding turns.** Tool output is the bulk of agent context, while the messages written by the user and the model carry the intent.
10. **Content-aware token estimates:** about 4 bytes per token for prose and code, about 1.5 for JSON, logs and numbers. A flat ratio under-counted tool output by half, so trims fired too late.
11. **Open WebUI's built-in context compaction must stay off.** It triggers at 80k tokens whatever the model's context, and keeps only 40 % of the messages. That was the cause of the "forgets everything every 1–2 messages" reports.
12. **Side calls reuse the chat's load options** (summaries, Auto Memory). A different `num_ctx` or other load option makes Ollama reload the model.

## Memory limits

13. **A wall, never an eject.** The Ollama service runs behind a fixed kernel memory limit sized so Ollama never reaches it. Nothing unloads a model on low memory: an unloading guard was tried, and it ejected the model mid-answer.
14. **No gates or watchdogs in the owner's own tools.** That means no free-RAM start checks and no low-memory kills, because a brief spike must not end an unattended task. Such limits are only for test runs.
15. **qwen3.6 stays at a 131072 context.** At 196608 the machine ran out of RAM and swapped. The 262144 context that Open WebUI used to send also took VRAM from the weights and halved reading speed.

## Models

16. **qwen3.6 runs with `use_mmap false`; Qwen4 with `use_mmap true`.** On this kernel a memory-mapped qwen3.6 kept being evicted from the file cache, so speed swung 10×. Qwen4 needs mmap so its 12 GB embedding table stays on disk; without mmap it would not fit.
17. **`num_batch 2048`** on the chat models. It roughly doubled prompt reading against batch 512.
18. **Vision: thinking off while an image is in play.** With thinking on, the vision models loop in their thinking whatever the sampling settings. Think in a model's Advanced Params overrides filters, so it must stay Default.
19. **Qwen4: never use the `medium` thinking level.** Its template accepts only `xhigh`, `high`, `low` and `off`.
20. **"-fast" model variants mean no thinking,** with Qwen's non-thinking sampling (0.7 / 0.8 / presence 1.5). A Modelfile cannot switch thinking off, so Think is set to Off on the Open WebUI entry.
21. **Ollama holds one chat model at a time.** Switching between qwen and gemma reloads about 20 GB, so side calls should use the chat's own model, not another big one.

## Tools

22. **Network work happens in tools, not in code execution.** The browser-side Python (Pyodide) has no sockets or TLS. Tools run on the server.
23. **Tools are attached to the models, and tool search is off.** Unattached tools are never offered to the model. Tool search cut descriptions to 400 characters and added a hop that small models handle badly.

## PC Agent

24. **Only messages typed in a chat reach the computer.** Internal calls (Auto Memory, summaries, actions, title generation) are answered locally, so they never start agent runs.
25. **Every toolkit filter skips PC Agent chats.** The agent keeps its own context on the computer. Trimming, memory extraction, hints, cache warnings and output cleanup only damage those chats. `tests/test_functions.py` checks every filter.
26. **Built for unattended runs:**
    - No step limit by default.
    - Tasks queue rather than being refused.
    - Auto-continue on early stops.
    - Crash backoff up to 10 minutes.
    - Tools that wait for a person are disabled.
    - Background subagents are disabled, because a headless run cut them off.
27. **Stuck detection nudges; it never stops the task.** The agent is told to record failed approaches in `PROGRESS.md` and switch approach. Failures are kept by the server and repeated in every auto-continue, so a context summary cannot erase them.
28. **Pause wraps up in at most 8 steps.** With 30 steps, a stuck agent used the wrap-up for 30 more retries.

## Skill discovery and recovery

29. **Keep the IDs in oversized skill lists when they fit.** Removing the middle hides callable skills. Use a stable order and shorten descriptions so tool rounds can reuse the same prefix.
30. **Flag gaps in rolling summaries.** A failed update can leave an older note looking current. Point to recent archive numbers without copying raw tool output into the system message.

## Memory and mid-task changes

31. **Rank facts when building the memory block.** Keep it stable on additions for prompt caching. Rebuild when an included fact changes or disappears, or the chat moves folders. A cached preference must not survive its deletion in the next injected block.
32. **Similar wording alone cannot replace a fact.** Numbers and negations can reverse meaning. Automatic replacements require a visible ID and matching prior text. On systems with flock, both writers lock the same per-user store during read, modify and save.
33. **Report observable progress.** Show active tools, elapsed time, completions, errors and queued messages. Distinguish hook pickup from task completion. Corrections can interrupt a retry wait. An already running command can still finish.

## Data safety and state

34. **A file that cannot be read is never replaced.** Memory and archive files that are damaged are renamed to `.corrupt-<time>`, and a file that cannot be opened is left alone and the write refused. Treating "unreadable" as "empty" once meant that the next save erased everything.
35. **Temporary chats leave nothing on disk:** no trim state, no archive, no memory state. The cost is that removed messages cannot be looked up.
36. **A message is recognised without what other filters add to it.** Trim state is anchored on message content, and hints, time stamps and image rules are added after Context Trim has run. A new filter that writes into user messages must be added to `_ADDED_RE` in `context_trim.py`, or every trim is forgotten on the next turn.
37. **Trim state belongs to a chat and a model.** Models answering side by side see different histories.

## Tools that must not stall the server

38. **Text from a model never decides how long the server is busy.** Regular expressions run in a separate process with a time limit, because Python cannot interrupt one. Large arithmetic is refused up front, and downloads have a limit on unpacked size and on total time.
39. **Resolve, check and connect in one step.** A tool that refuses private addresses connects to the address it checked. Looking the name up a second time lets it point somewhere else.
40. **The PC Agent's prompt goes to the agent on stdin.** As an argument, a message starting with `-` is read as an option, and more than 128 KB cannot be passed at all.
41. **A message is only given up when it was answered.** Queued messages are taken over by the chat's next message, a crash before the first reply sends the same prompt again, and a message that arrives as a task ends starts a new one.
