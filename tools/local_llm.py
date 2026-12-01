#!/usr/bin/env python3
"""Hand large-input jobs to a local Ollama model instead of Claude.

Use for big, mechanical reads (summarize, extract, classify, search a pile of
text) where sending the whole input through Claude would cost a lot of tokens,
or where the data should not leave this computer. Claude then works from the
local model's (much shorter) output.

Stdlib only, so it runs on Windows with any Python 3.8+ and no pip install.
Needs Ollama running on this machine (`ollama serve`, or the Ollama tray app).

    python tools/local_llm.py list
    python tools/local_llm.py run -m qwen3:14b -p "Summarize the key decisions" -f notes.txt
    type big.log | python tools/local_llm.py run -p "List every error with its timestamp" --stdin

Environment variables (all optional):
    OLLAMA_HOST        default http://localhost:11434
    LOCAL_LLM_MODEL    model to use when -m is not given
    LOCAL_LLM_MAX_CTX  context-window cap in tokens (default 32768)

Why the context handling matters: Ollama's default context window is small
(a few thousand tokens) and it silently drops input past it. This script sets
`num_ctx` per request from the input size, capped by the model's own limit and
by --max-ctx, and splits anything larger into chunks (map, then merge).
"""
import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request

HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
if not HOST.startswith("http"):
    HOST = "http://" + HOST
DEFAULT_MAX_CTX = int(os.environ.get("LOCAL_LLM_MAX_CTX", "32768"))
CHARS_PER_TOKEN = 3.5  # conservative estimate: overestimates tokens, never under
PROMPT_OVERHEAD = 600  # tokens reserved for instructions and chat template


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def api(path, payload=None, timeout=60):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        HOST + path, data=data, headers={"Content-Type": "application/json"},
        method="GET" if payload is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        sys.exit("Ollama error %s on %s: %s" % (e.code, path, body))
    except urllib.error.URLError as e:
        sys.exit("Cannot reach Ollama at %s (%s). Is it running? Start it with "
                 "`ollama serve` or the Ollama app." % (HOST, e.reason))


def est_tokens(text):
    return int(math.ceil(len(text) / CHARS_PER_TOKEN))


def model_info(name):
    """Return (max_context, details) for a model, from /api/show."""
    show = api("/api/show", {"model": name})
    ctx = None
    for key, val in (show.get("model_info") or {}).items():
        if key.endswith(".context_length"):
            ctx = int(val)
            break
    return ctx, show.get("details") or {}


def list_models():
    return api("/api/tags").get("models", [])


def pick_model(requested):
    models = list_models()
    if not models:
        sys.exit("Ollama has no models. Pull one first, e.g. `ollama pull qwen3:14b`.")
    names = [m["name"] for m in models]
    want = requested or os.environ.get("LOCAL_LLM_MODEL")
    if want:
        if want in names:
            return want
        if want + ":latest" in names:
            return want + ":latest"
        sys.exit("Model %r not found. Installed: %s" % (want, ", ".join(names)))
    best = max(models, key=lambda m: m.get("size", 0))["name"]
    log("[local_llm] no model given; using largest installed: %s "
        "(set LOCAL_LLM_MODEL or pass -m to choose)" % best)
    return best


def chat(model, system, user, num_ctx, num_predict, temperature, timeout):
    t0 = time.time()
    resp = api("/api/chat", {
        "model": model,
        "stream": False,
        "think": False,  # disable extended thinking for Qwen3/Gemma4; ignored by others
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "options": {"num_ctx": num_ctx, "num_predict": num_predict,
                    "temperature": temperature},
    }, timeout=timeout)
    log("[local_llm] %s: %s prompt tokens, %s output tokens, %.0fs, num_ctx=%d" % (
        model, resp.get("prompt_eval_count", "?"), resp.get("eval_count", "?"),
        time.time() - t0, num_ctx))
    if resp.get("done_reason") == "length":
        log("[local_llm] WARNING: output hit the --max-output limit and was cut off.")
    return (resp.get("message") or {}).get("content", "")


def split_text(text, max_tokens):
    """Split on paragraph, then line, then hard boundaries to fit max_tokens."""
    max_chars = int(max_tokens * CHARS_PER_TOKEN)
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        pieces = [para]
        if len(para) > max_chars:
            pieces = para.split("\n")
        for piece in pieces:
            while len(piece) > max_chars:  # single huge line
                if cur:
                    chunks.append(cur)
                    cur = ""
                chunks.append(piece[:max_chars])
                piece = piece[max_chars:]
            sep = "\n\n" if cur else ""
            if len(cur) + len(sep) + len(piece) > max_chars:
                chunks.append(cur)
                cur = piece
            else:
                cur += sep + piece
    if cur.strip():
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


SYSTEM = ("You are a careful assistant processing a document for another AI. "
          "Be faithful to the source: do not invent facts, names, numbers or "
          "quotes. If something is not in the input, say so.")


def run_task(model, task, text, cap, max_output, temperature, timeout, depth=0):
    budget = cap - max_output - PROMPT_OVERHEAD - est_tokens(task)
    if budget < 1000:
        sys.exit("Context cap %d is too small for this task and output size; "
                 "raise --max-ctx or lower --max-output." % cap)
    need = est_tokens(text)
    if need <= budget:
        num_ctx = min(cap, int(math.ceil((need + max_output + PROMPT_OVERHEAD +
                                          est_tokens(task)) / 2048.0)) * 2048)
        user = "TASK:\n%s\n\nINPUT:\n<<<\n%s\n>>>" % (task, text)
        return chat(model, SYSTEM, user, num_ctx, max_output, temperature, timeout)

    if depth > 3:
        sys.exit("Input still too large after several merge rounds; raise --max-ctx.")
    chunks = split_text(text, budget)
    log("[local_llm] input ~%d tokens > budget %d; processing %d chunks" % (
        need, budget, len(chunks)))
    partials = []
    for i, chunk in enumerate(chunks, 1):
        sub = ("%s\n\n(This is part %d of %d of a larger input. Do the task for "
               "this part only. Your output will be merged with the other parts, "
               "so keep specifics: names, numbers, dates, quotes, locations.)"
               % (task, i, len(chunks)))
        partials.append("### Part %d of %d\n%s" % (
            i, len(chunks),
            run_task(model, sub, chunk, cap, max_output, temperature, timeout, depth + 1)))
    merge = ("%s\n\nThe INPUT below is the results of doing that task separately "
             "on %d consecutive parts of one large document. Merge them into one "
             "final answer to the task: remove duplicates, keep all specifics, "
             "do not mention the parts." % (task, len(chunks)))
    return run_task(model, merge, "\n\n".join(partials), cap, max_output,
                    temperature, timeout, depth + 1)


def cmd_list(_args):
    models = list_models()
    if not models:
        print("No models installed.")
        return
    print("%-40s %9s %8s %10s %s" % ("MODEL", "SIZE_GB", "PARAMS", "MAX_CTX", "QUANT"))
    for m in sorted(models, key=lambda m: -m.get("size", 0)):
        ctx, details = model_info(m["name"])
        print("%-40s %9.1f %8s %10s %s" % (
            m["name"], m.get("size", 0) / 1e9, details.get("parameter_size", "?"),
            ctx or "?", details.get("quantization_level", "?")))


def cmd_run(args):
    parts = []
    for path in args.file or []:
        with open(path, encoding="utf-8", errors="replace") as fh:
            parts.append("===== FILE: %s =====\n%s" % (path, fh.read()))
    if args.stdin:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        parts.append(sys.stdin.read())
    if not parts:
        sys.exit("No input: pass -f FILE (repeatable) and/or --stdin.")
    text = "\n\n".join(parts)

    model = pick_model(args.model)
    model_ctx, _ = model_info(model)
    cap = min(args.max_ctx, model_ctx) if model_ctx else args.max_ctx
    log("[local_llm] model=%s, model max ctx=%s, using cap=%d, input ~%d tokens" % (
        model, model_ctx or "unknown", cap, est_tokens(text)))

    out = run_task(model, args.prompt, text, cap, args.max_output,
                   args.temperature, args.timeout)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(out)
        log("[local_llm] wrote %s" % args.out)
    else:
        print(out)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list installed models with context limits")
    r = sub.add_parser("run", help="run a task over files/stdin on a local model")
    r.add_argument("-p", "--prompt", required=True, help="the task, in plain words")
    r.add_argument("-f", "--file", action="append", help="input file (repeatable)")
    r.add_argument("--stdin", action="store_true", help="read input from stdin")
    r.add_argument("-m", "--model", help="Ollama model name (default: $LOCAL_LLM_MODEL or largest)")
    r.add_argument("-o", "--out", help="write result to this file instead of stdout")
    r.add_argument("--max-ctx", type=int, default=DEFAULT_MAX_CTX,
                   help="context-window cap in tokens (default %(default)s); higher uses more VRAM")
    r.add_argument("--max-output", type=int, default=4096, help="max output tokens per call")
    r.add_argument("--temperature", type=float, default=0.2)
    r.add_argument("--timeout", type=int, default=1800, help="seconds per model call")
    args = ap.parse_args()
    {"list": cmd_list, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    main()
