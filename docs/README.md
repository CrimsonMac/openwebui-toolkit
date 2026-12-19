# Project docs

The main [README](../README.md) explains what each extension does and how to set it up. The files here record everything else: what was done and when, why things are the way they are, what the platform does behind the scenes, and what is still open.

| File | What it holds |
|---|---|
| [history.md](history.md) | Every piece of work in date order, with its commits, the reason for it and how it was checked |
| [decisions.md](decisions.md) | Design decisions that must not be undone by accident, each with the reason |
| [open-webui-internals.md](open-webui-internals.md) | How Open WebUI and Ollama actually behave, learned from their source code and logs |
| [status.md](status.md) | Version and verification level of every extension, and the open items |
| [testing.md](testing.md) | How the tests work, what each test file covers, and the results of the live runs against a real model |

## Keeping the docs current

Every change updates the docs in the same commit:

- **history.md:** a dated entry with the commit, what changed, why and how it was verified.
- **status.md:** the new version or verification level, and any item opened or closed.
- **decisions.md:** any new rule the code now depends on, with its reason.
- **open-webui-internals.md:** anything new learned about Open WebUI or Ollama.
- **README.md:** the extension tables and setup sections.

Write facts only. Mark what was not verified as unverified. Keep personal and machine-specific details (names, addresses, hostnames, local paths, keys) out of these files.
