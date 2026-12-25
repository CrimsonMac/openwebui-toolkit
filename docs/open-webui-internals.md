# Open WebUI and Ollama internals

Behaviour learned from the Open WebUI source code (0.13.3–0.13.5; the hooks, the skill list and the precedence rules below were checked again in 0.14.0) and from Ollama's logs. It is easy to get wrong when writing extensions. Re-check after major upgrades.

## Filters and the tool loop

- **Hooks per round:** the first request of a reply runs `inlet` and then `request`. Every tool round runs only `request`, and a filter without that method is skipped on those rounds.
- **What `request` receives:** the messages as `inlet` left them at the start of the reply (including any note the filter put in the system prompt), plus all the new tool messages. The loop does not keep the hook's output for the next round.
- **Options carry over:** tool rounds reuse the first request's options, so `think=false` or sampling set in `inlet` stays on for the whole reply.
- **Streaming:** stream chunks pass through a `stream` hook, and the last chunk carries `usage`.
- **Precedence:** `options.think` set by a filter is moved to the request root and reaches Ollama. A model's own Advanced Params are applied after the filters. A Think set there always wins, On as well as Off. Sampling values set there only fill in what is missing, so a filter's temperature or penalty wins over them.
- **Built-in context compaction** (Admin Panel → Settings → Interface → Context Compaction):
  - It runs before any filter, also inside tool loops.
  - It triggers at a fixed token threshold (default 80000) regardless of `num_ctx`.
  - It keeps 40 % of the messages.
  - It leaves a `[CONVERSATION SUMMARY]` marker in the system prompt.

## Functions and tools

- **Saved code is reformatted** (black). Compare installed code with the repo by AST, not by hash.
- **Updates apply live:** the function cache reloads when a function's content in the database changes, so a pipe or filter update needs no restart.
- **Plugin requirements:** Open WebUI runs `pip` at every start for each plugin's `requirements:` line. A uv-tool install ships without `pip`, so those installs fail until `pip` is added to its environment; an upgrade may remove it again.
- **Tools must be attached:** they reach the model only when attached to the model, or picked in the chat's `+` menu.
- **Tool search** wraps tools behind a search step and cuts descriptions (400 characters by default).
- **Skill lists in 0.13.5.** With native built-in skill tools, middleware builds an `<available_skills>` manifest of accessible active skills. It can insert a hidden `list_available_skills` call and result when the last result differs. The result can carry only a call ID and content, so match it to the assistant call by ID. The `view_skill` argument is the skill ID, which can differ from its display name. Other modes can put the list in the system message instead.
- **Code execution** (Pyodide) runs in the browser tab: no sockets, no TLS. Open WebUI's default prompt still suggests it can make API calls.
- **Internal calls** (title and tag generation, Auto Memory, summaries, actions) reach a pipe like normal requests. They can be told apart by `__task__`, a missing chat id, or `stream: false`.

## Chats

- **Replies run on the server:** a chat reply runs as a server-side background task, so closing the browser tab does not stop it. Only the Stop button or a server restart does.
- **Message queue:** with "Message queue" on (Settings → Interface, the default), a message sent during a reply waits in the browser until the reply ends. A tab opened before the setting changed keeps the old behaviour until it is reloaded.
- **Folders** give Auto Memory its per-project scope; chats outside folders share the user memory.

## Database edits

- Change settings through the UI where possible.
- For scripted changes, use Open WebUI's own model classes with the service stopped, after backing up `webui.db`.
- Reading the SQLite database read-only (`?mode=ro`) is safe while it runs.
- Changing the text of a knowledge file updates its index but not the original upload, and a later reindex reads the upload again. Change both.
- Plain `def` hooks and tool methods are turned into `async def` when a plugin is loaded (0.14.0).
- Re-indexing knowledge after an embedding model change needs an admin session in the UI (Admin Panel → Settings → Documents → Reindex). Files attached in older chats keep their old vectors.

## Ollama

- **Load options:** a request with different load options (`num_ctx`, `num_batch`, …) than the loaded model's makes Ollama reload it.
- **Overflow:** when a prompt is longer than `num_ctx`, Ollama silently drops the oldest messages to fit and leaves almost no room for the reply. It logs `truncated = 1`.
- **Prompt cache:** llama-server keeps saved prompt states in RAM (`--cache-ram`, default 8192 MiB) plus context checkpoints. A new copy is stored whenever a request shares little of its start with the previous one. `LLAMA_ARG_CACHE_RAM` and `LLAMA_ARG_CTX_CHECKPOINTS` in the service environment are passed on; the log shows the limit.
- **Cache reuse:** a long prompt is restored instantly after an unrelated short request, so side calls do not cost the chat its cache.
- **`prompt_eval_count`** reports the full prompt even when most of it came from the cache.
- **Context size:** the size of a loaded model is shown by `/api/ps`.
- **Anthropic Messages API:** Ollama speaks it, so Claude Code can run against a local model.
  - qwen3.6's chat template rejects a system message that isn't first, and Claude Code sends one second, so it needs a relay that folds it into the user message.
  - Qwen4's template accepts it.
- **Version differences:**
  - Qwen4 needs Ollama 0.40.21 or later.
  - A memory-mapped model is read from disk lazily after a load ("lazy read enabled" in the journal), so its first prompt is slow.
