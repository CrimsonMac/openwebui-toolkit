# Qwen4 preset

Setting up Qwen4-35B-A3B on Ollama with a 12 GB card and about 30 GB of RAM, and the Open WebUI settings to go with it. Measured with the uncensored community build [AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF](https://huggingface.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF) (official base: [Qwen/Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B)); everything except the download line applies to the official GGUF as well.

## Requirements

- **Ollama 0.40.21 or newer.** Older versions know the architecture but not the tokenizer, and loading fails with `unknown pre-tokenizer type: 'qwen4'`.
- About 36 GB of disk for the IQ4_XS build, on an SSD: part of the model is read from disk while it runs (see below).

## Which file

The GGUF holds a 12 GB n-gram embedding table (`per_layer_token_embd.weight`) next to the usual weights. llama.cpp reads its rows from disk on demand when the model is memory-mapped, so it costs disk reads, not RAM. What has to fit in VRAM plus RAM is the rest:

| Build | File | Without the table | Top-1 agreement with BF16 (card) |
|---|---|---|---|
| AD-IQ3_S | 31.1 GB | 19.6 GB | 86.5 % |
| **AD-IQ4_XS** | 35.4 GB | 22.6 GB | 88.0 % |
| AD-Q4_K_M | 38.6 GB | 24.5 GB | 88.8 % |

IQ4_XS needs about as much memory as a Q4_K_M Qwen3.6 35B and loses less than a point against Q4_K_M. Q4_K_M needs 2 GB more, which is too much for a 21 GiB memory limit on the Ollama service.

```
ollama pull hf.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF:IQ4_XS
```

## Modelfiles

Three entries from one download: the main one, a `-vision` copy for image chats (same model, gets the Steady Vision filter), and `-fast` for quick answers: no thinking, text only (no image projector, which leaves about 1 GB more VRAM for weights).

```
FROM hf.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF:IQ4_XS
PARAMETER num_ctx 131072
PARAMETER num_batch 2048
PARAMETER use_mmap true
PARAMETER temperature 1
PARAMETER top_p 0.95
PARAMETER top_k 20
PARAMETER min_p 0
PARAMETER presence_penalty 0
```

```
ollama create qwen4-uncensored -f Modelfile
ollama create qwen4-uncensored-vision -f Modelfile
```

For `-fast`, use Qwen's non-thinking sampling (`temperature 0.7`, `top_p 0.8`, `presence_penalty 1.5`; the rest as above) and replace the `FROM` line with the path of the model file alone, which this prints:

```
ollama show hf.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF:IQ4_XS --modelfile | awk '/^FROM/{print $2; exit}'
```

Why these values:

- `use_mmap true` is required, and has to be written out. Without mmap the 12 GB table is loaded into RAM. Ollama turns mmap off by itself when the file is larger than free RAM, which it always is here. Check the log after loading: `journalctl -u ollama | grep "lazy read enabled"`.
- Sampling is Qwen's recommendation for thinking mode: unlike Qwen3.6, Qwen4 is meant to think without a presence penalty. Without thinking (`-fast`), Qwen recommends the presence penalty of 1.5 again.
- The cache is small for this architecture: 131072 tokens take about 1.7 GB of VRAM at q8_0. Doubling the context would push about 2 GB of weights from the GPU to RAM, which does not fit under a 21 GiB limit.

## Measured

RTX 4070 SUPER 12 GB with about 2 GB used by the desktop, Ryzen 5 7600, Ollama service limited to 21 GiB RAM and no swap:

| | Qwen4 IQ4_XS | Qwen3.6 Q4_K_M, same machine |
|---|---|---|
| Load, from disk / already cached | 105 s / 15-25 s | about 35 s |
| Split CPU/GPU | 66/34 (`-fast`: 63/37) | |
| Reading a 10k-token prompt | about 1820 tokens/s; 900-1300 on the first prompts after a load | 2300-2850 tokens/s |
| Writing | 38-40 tokens/s | 40-50 tokens/s |
| Ollama service memory, peak | 19.4 GB, about 16.5 GB of it file cache that can be dropped | 19.3 GB over long chats |

Reading is slower mainly because of the memory mapping that the embedding table needs: the weights that stay in RAM are read from disk on first use after a load, and they cannot sit in the pinned memory that makes copies to the GPU fast, which Qwen3.6 gets with `use_mmap false`. The GPU holds about as much of either model (4.4 vs 4.5 GB). `num_batch 4096` measured the same as 2048 once warm.

Checked once each and working: thinking on, off, `low` and `high`; a tool call and the answer after the tool result; reading the colours of a simple test image; a short Claude Code task through [PC Agent](../README.md#pc-agent-in-detail) (Claude Code pointed at the Ollama model), answered correctly in 5 steps.

## Thinking levels

The chat template runs at reasoning effort `high` by default and knows four levels: `xhigh`, `high`, `low` and `off`. Ollama's `think` passes them on: `true`, `"high"`, `"low"`, `"xhigh"`, or `false` for off. **`"medium"` is not a level here**: the template throws `Unexpected reasoning effort medium` and the chat fails. Open WebUI's Think switch under Advanced Params puts `medium` in as soon as it is switched from On to a level, so set it to Default, On or Off, or type `low`, `high` or `xhigh` into it. The Quick Answer and Steady Vision filters send `false`, which works.

## Open WebUI

Same setup as the Qwen3.6 entries:

| What | Setting |
|---|---|
| Advanced Params | Leave temperature, top_p, top_k, presence penalty and context length at Default: the Modelfile has them. Think: Default (see above). Reasoning Effort: not set. Function calling: native |
| Filters | The ones the Qwen3.6 entries use. Steady Vision on the `-vision` entry |
| Tools, skills, knowledge | As on the matching Qwen3.6 entry |
| Capabilities | Vision on for `qwen4-uncensored` and `-vision`, off for `-fast` |
| `-fast` only | Think: Off. A Modelfile cannot switch thinking off, so it has to be set here |

If the Context Trim or Cache Watch valve `read_tokens_per_second` was set from a Qwen3.6 measurement, note that Qwen4 reads about a quarter slower, and half as fast right after a load: time estimates will be optimistic, and Context Trim's `max_reread_seconds` cap (if used) keeps twice as much history as intended.

## Things to know

- The uncensored build changes the weights to remove refusals, at a small cost in fidelity (the agreement column above). Its card marks vision quality, tool use and long contexts as not yet fully tested on the edited weights.
- The template keeps earlier turns' thinking in the prompt (`preserve_thinking` on by default), so long chats with thinking fill the context faster than with Qwen3.6.
- The repository also contains `lock_nonple.py`, which the card suggests running with sudo to lock the weights in RAM. It is not needed for the setup above.
