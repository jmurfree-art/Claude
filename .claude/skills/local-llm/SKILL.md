---
name: local-llm
description: >-
  Offload large-input, mechanical text work to a local Ollama model on the
  user's Windows PC instead of reading it all through Claude. Use when an
  input is big (roughly 50k+ tokens / 200 KB+ of text: long logs, exports,
  transcripts, many files) and the job is summarize, extract, classify,
  search or tag; or when the data is private (patient info, financials) and
  should not leave the machine. Triggers: "use the local model", "use
  Ollama", "this file is huge", "save tokens", "run it locally".
---

# Local LLM (Ollama) for large-token work

The user has Ollama on their Windows PC (models in `C:\Users\jmurf\.ollama\models`).
`tools/local_llm.py` sends a task plus files to it and returns the result. Claude reads
the short result instead of the whole input.

## Only works when this session runs on the PC

Ollama listens on `localhost:11434` of the PC. A cloud session cannot reach it. Check
first with `python tools/local_llm.py list`; if it says it cannot reach Ollama, tell
the user (start the Ollama app, or run the session locally) and don't pretend.

## When to use it

| Use the local model | Keep it in Claude |
|---|---|
| Summarize / condense a huge file or folder | Final decisions, advice, anything shipped to a person |
| Pull out every X (errors, names, dates, prices) | Code edits and reviews |
| Classify or tag many items | Short inputs (it is slower than just reading them) |
| Private data that should stay on the PC (PHI) | Anything needing exact reasoning or math |

## How

```bash
python tools/local_llm.py list                       # models, size, max context
python tools/local_llm.py run -p "TASK" -f a.txt -f b.txt -o result.md
some_command | python tools/local_llm.py run -p "TASK" --stdin
```

- `-m MODEL` picks a model (else `$LOCAL_LLM_MODEL`, else the largest installed; the
  largest may be slow if it doesn't fit in VRAM — prefer a mid-size one).
- `--max-ctx N` (default 32768) caps the context window. Bigger = more input per call but
  more VRAM. Inputs over the cap are split into chunks and merged automatically.
- Write the task concretely: what to extract, what format to return, "keep exact numbers".
- Timing and token counts go to stderr; the result goes to stdout or `-o`.

## Trust the output less than your own reading

Local models are weaker than Claude and can drop or invent details, especially when
chunked. Treat the result as a lead: spot-check any specific fact (number, name, date,
quote) that the answer depends on against the source with grep before relying on it,
and say which parts came from the local model.
