#!/usr/bin/env python3
"""train_free_gpu.py - equal-data QLoRA comparison on free 16 GB T4 GPUs.

Target: Google Colab / Kaggle (Linux x86-64, Tesla T4, no credit card).
Same experiment as tools/modal_train.py, retargeted to Turing hardware:

  * 4-bit NF4 QLoRA (`load_in_4bit`, double quant, fp16 compute) so a 7B model
    fits ~8-10 GB peak on a 16 GB T4.
  * `fp16=False, bf16=False` in SFTConfig (disables PyTorch GradScaler so
    Turing GPUs never hit BFloat16 unscale errors) while keeping frozen weights
    in float16/NF4 and trainable LoRA adapters in float32.
  * batch 1 / grad-accum 8 / gradient checkpointing / max_length 1024.
  * Evaluation is REAL: candidates are compiled and executed through
    benchmarks/model_bench/harness.py SCORE[lang] against heldout_tasks.py,
    with the same uses_file / fixed_stdin setup eval_heldout.py uses.
"""

import argparse
import gc
import json
import math
import os
import subprocess
import sys

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)
sys.path.insert(0, TOOLS)

from modal_train import (  # noqa: E402
    CORPUS, SYSTEM_PROMPT, TEXT_KEY, USER_TEMPLATE,
)

DEFAULT_MODEL = "Qwen/Qwen2.5-Coder-7B-Instruct"
FAST_MODEL = "Qwen/Qwen2.5-Coder-3B-Instruct"
LORA_R = 16
LORA_ALPHA = 32
EPOCHS = 3
MAX_LEN = 1024

LANG_LABEL = {"aic": "AIC", "c": "C", "python": "Python"}
PIP_DEPS = ["bitsandbytes", "peft", "trl", "accelerate", "datasets"]

COLAB_INSTALL = "!pip install -q bitsandbytes peft trl accelerate datasets"


def wilson(k, n, z=1.96):
    """95% Wilson score interval (same formula as eval_heldout.py)."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


# --------------------------------------------------------------- check mode
def check():
    problems = []
    for lang, path in CORPUS.items():
        if not os.path.exists(path):
            problems.append("missing corpus: " + os.path.relpath(path, REPO))
            continue
        rows = [json.loads(l) for l in open(path) if l.strip()]
        if not rows:
            problems.append("empty corpus: " + path)
            continue
        keys = set(rows[0].keys())
        need = {"task_id", "tier", "spec", TEXT_KEY[lang], "expected"}
        if not need.issubset(keys):
            problems.append(
                os.path.basename(path) + ": missing " + str(sorted(need - keys))
                + " (has " + str(sorted(keys)) + ")")
            continue
        print("[OK] %-6s %4d records  keys=%s" % (lang, len(rows), sorted(keys)))

    for f in ("aic.py", "aic_codegen.py", "compiler.py", "lib",
              "benchmarks/model_bench/heldout_tasks.py",
              "benchmarks/model_bench/harness.py"):
        if not os.path.exists(os.path.join(REPO, f)):
            problems.append("missing " + f)

    if problems:
        for p in problems:
            print("[ERR] " + p)
        return 1

    lo, hi = wilson(35, 50)
    assert abs(lo - 0.5622) < 1e-3 and abs(hi - 0.8090) < 1e-3, (lo, hi)
    assert wilson(0, 0) == (0.0, 0.0)
    print("[OK] wilson CI self-check passed")

    missing = [m for m in ("torch", "transformers", "peft", "trl",
                           "bitsandbytes") if not _can_import(m)]
    if missing:
        print("[INFO] not installed here: " + ", ".join(missing))
        print("[INFO] in Colab/Kaggle run: " + COLAB_INSTALL)
    if not _which("gcc"):
        print("[WARN] gcc not found; C evaluation will fail (Colab/Kaggle ship it)")
    print("[OK] layout valid; 16 GB T4 profile ready.")
    return 0


def _can_import(name):
    try:
        __import__(name)
        return True
    except Exception:
        return False


def _which(binary):
    from shutil import which
    return which(binary)


def _load_4bit_model(AutoModelForCausalLM, model_name, bnb, torch):
    try:
        model = AutoModelForCausalLM.from_pretrained(
            model_name, quantization_config=bnb, device_map="auto",
            dtype=torch.float16, trust_remote_code=True)
    except TypeError:
        model = AutoModelForCausalLM.from_pretrained(
            model_name, quantization_config=bnb, device_map="auto",
            torch_dtype=torch.float16, trust_remote_code=True)
    for p in model.parameters():
        if p.dtype == torch.bfloat16:
            p.data = p.data.to(torch.float16)
    for b in model.buffers():
        if b.dtype == torch.bfloat16:
            b.data = b.data.to(torch.float16)
    return model


# ------------------------------------------------------------ training path
def _load_rows(language, data_budget):
    path = CORPUS[language]
    rows = [json.loads(l) for l in open(path) if l.strip()]
    if len(rows) < data_budget:
        raise SystemExit(
            "corpus %s has %d records but --data-budget is %d; "
            "equal-data requires every language to reach the budget"
            % (os.path.basename(path), len(rows), data_budget))
    return rows[:data_budget]


def train_one(language, data_budget, model_name, out_dir):
    import torch
    from datasets import load_dataset
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from peft import LoraConfig, get_peft_model
    from trl import SFTConfig, SFTTrainer

    rows = _load_rows(language, data_budget)
    key = TEXT_KEY[language]

    tmp = os.path.join(out_dir, "train_%s.jsonl" % language)
    with open(tmp, "w") as f:
        for r in rows:
            f.write(json.dumps({"messages": [
                {"role": "system", "content": SYSTEM_PROMPT[language]},
                {"role": "user",
                 "content": USER_TEMPLATE.format(spec=r["spec"], lang=language)},
                {"role": "assistant", "content": r[key]},
            ]}) + "\n")

    raw = load_dataset("json", data_files={"train": tmp})["train"]
    raw = raw.remove_columns([c for c in raw.column_names if c != "messages"])

    tok = AutoTokenizer.from_pretrained(model_name, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    bnb = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.float16,
        bnb_4bit_use_double_quant=True,
    )
    model = _load_4bit_model(AutoModelForCausalLM, model_name, bnb, torch)
    model.config.use_cache = False
    try:
        model.gradient_checkpointing_enable(
            gradient_checkpointing_kwargs={"use_reentrant": False})
    except TypeError:
        model.gradient_checkpointing_enable()
    model.enable_input_require_grads()

    peft_config = LoraConfig(
        r=LORA_R, lora_alpha=LORA_ALPHA, lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"],
        bias="none", task_type="CAUSAL_LM")
    model = get_peft_model(model, peft_config)

    for p in model.parameters():
        if p.requires_grad:
            p.data = p.data.to(torch.float32)
        elif p.dtype == torch.bfloat16:
            p.data = p.data.to(torch.float16)
    for b in model.buffers():
        if b.dtype == torch.bfloat16:
            b.data = b.data.to(torch.float16)

    all_dtypes = sorted({str(p.dtype) for p in model.parameters()})
    tr_dtypes = sorted({str(p.dtype) for p in model.parameters() if p.requires_grad})
    print("[INFO] param dtypes=%s  trainable dtypes=%s" % (all_dtypes, tr_dtypes))

    adapter_dir = os.path.join(out_dir, "%s_%d" % (language, data_budget))
    cfg_kwargs = dict(
        output_dir=adapter_dir,
        num_train_epochs=EPOCHS,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=8,
        gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
        learning_rate=2e-4,
        logging_steps=5,
        save_strategy="epoch",
        report_to="none",
        packing=False,
        fp16=False,             # Disable GradScaler; 4-bit compute stays fp16
        bf16=False,             # T4 has no native bf16
    )
    try:
        cfg = SFTConfig(max_length=MAX_LEN, **cfg_kwargs)
    except TypeError:
        cfg = SFTConfig(max_seq_length=MAX_LEN, **cfg_kwargs)

    trainer = SFTTrainer(model=model, args=cfg, train_dataset=raw,
                         processing_class=tok)
    trainer.train()
    trainer.model.save_pretrained(adapter_dir)
    tok.save_pretrained(adapter_dir)

    del trainer, model
    gc.collect()
    torch.cuda.empty_cache()
    return {"language": language, "examples": len(rows), "adapter": adapter_dir}


# --------------------------------------------------------------- eval path
def evaluate(language, data_budget, model_name, out_dir):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from peft import PeftModel

    sys.path.insert(0, os.path.join(REPO, "benchmarks", "model_bench"))
    sys.path.insert(0, REPO)
    import harness
    from heldout_tasks import TASKS

    adapter_dir = os.path.join(out_dir, "%s_%d" % (language, data_budget))
    tok = AutoTokenizer.from_pretrained(adapter_dir, trust_remote_code=True)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    bnb = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.float16,
        bnb_4bit_use_double_quant=True,
    )
    base = _load_4bit_model(AutoModelForCausalLM, model_name, bnb, torch)
    model = PeftModel.from_pretrained(base, adapter_dir)
    model.eval()
    device = next(model.parameters()).device

    results = []
    for idx, t in enumerate(TASKS, 1):
        msg = [{"role": "system", "content": SYSTEM_PROMPT[language]},
               {"role": "user",
                "content": USER_TEMPLATE.format(spec=t["spec"], lang=language)}]
        try:
            enc = tok.apply_chat_template(
                msg, return_tensors="pt", add_generation_prompt=True,
                return_dict=True)
        except TypeError:
            enc = tok.apply_chat_template(
                msg, return_tensors="pt", add_generation_prompt=True)

        if isinstance(enc, torch.Tensor):
            inputs = {"input_ids": enc.to(device)}
        else:
            inputs = {k: v.to(device) for k, v in enc.items()}
        in_len = inputs["input_ids"].shape[1]

        with torch.no_grad():
            out = model.generate(
                **inputs, max_new_tokens=512, do_sample=False,
                pad_token_id=tok.pad_token_id)
        text = tok.decode(out[0][in_len:], skip_special_tokens=True)
        code = harness.extract_code(text)

        task = dict(t)
        res = harness.SCORE[language](code, task)
        passed = bool(res.get("ran") and res.get("output") == t["expected"])
        results.append({
            "task_id": t["task_id"], "pass": passed,
            "error_category": res.get("cat", "none"),
            "silent_wrong": bool(res.get("silent", False)),
            "raw_output": res.get("output", ""),
            "compiler_stderr": res.get("compiler_stderr", ""),
        })
        if idx % 10 == 0 or idx == len(TASKS):
            ok_so_far = sum(1 for r in results if r["pass"])
            print("    eval %s: %d/%d done (%d passed)" % (
                language, idx, len(TASKS), ok_so_far))

    ok = sum(1 for r in results if r["pass"])
    silent = sum(1 for r in results if r["silent_wrong"])
    payload = {"language": language, "budget": data_budget, "model": model_name,
               "passed": ok, "silent_wrong": silent, "total": len(TASKS),
               "results": results}
    path = os.path.join(out_dir, "results_qlora_%d_%s.json" % (data_budget, language))
    with open(path, "w") as f:
        json.dump(payload, f, indent=2)

    del model, base
    gc.collect()
    torch.cuda.empty_cache()
    return {"language": language, "heldout_passed": ok,
            "silent_wrong": silent, "heldout_total": len(TASKS),
            "eval_file": path}


# --------------------------------------------------------------- reporting
def report(rows, data_budget, model_name):
    print("")
    print("=== equal-data QLoRA comparison  model=%s  budget=%d ===" % (
        model_name, data_budget))
    print("-" * 78)
    print("%-8s %8s %10s %22s %8s %8s" % (
        "cell", "n train", "pass@1", "95% Wilson CI", "silent", "total"))
    print("-" * 78)
    for r in rows:
        if "error" in r:
            continue
        k = r.get("heldout_passed", 0)
        n = r.get("heldout_total", 0) or 1
        lo, hi = wilson(k, n)
        silent = r.get("silent_wrong",
                       sum(1 for x in r.get("results", []) if x.get("silent_wrong")))
        print("%-8s %8d %9.1f%% %10.1f%% - %5.1f%% %8d %8d" % (
            LANG_LABEL[r["language"]], r.get("examples", 0),
            100.0 * k / n, 100.0 * lo, 100.0 * hi, silent, n))
    print("-" * 78)
    for r in rows:
        if "error" in r:
            print("[ERR] %s: %s" % (r["language"], r["error"]))
    print("")


def run(args):
    if args.install_deps:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q"] + PIP_DEPS,
                       check=False)
    languages = [x.strip() for x in args.languages.split(",") if x.strip()]
    for lang in languages:
        if lang not in CORPUS:
            raise SystemExit("unknown language %r (expected aic, c, python)" % lang)
    model_name = args.model or DEFAULT_MODEL
    os.makedirs(args.out_dir, exist_ok=True)

    rows = []
    for lang in languages:
        print(">>> training %s on %d examples" % (lang, args.data_budget))
        try:
            tr = train_one(lang, args.data_budget, model_name, args.out_dir)
        except Exception as e:
            rows.append({"language": lang, "error": str(e)})
            print("[ERR] train %s: %s" % (lang, e))
            continue
        print(">>> evaluating %s against heldout_tasks.py" % lang)
        try:
            ev = evaluate(lang, args.data_budget, model_name, args.out_dir)
        except Exception as e:
            rows.append({"language": lang, **tr, "error": str(e)})
            print("[ERR] eval %s: %s" % (lang, e))
            continue
        rows.append({**tr, **ev})
        print("    %s: %d/%d" % (lang, ev["heldout_passed"], ev["heldout_total"]))

    report(rows, args.data_budget, model_name)
    summary_path = os.path.join(out_dir if False else args.out_dir,
                                "summary_qlora_%d.json" % args.data_budget)
    with open(summary_path, "w") as f:
        json.dump(rows, f, indent=2)
    print("summary written: " + summary_path)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true",
                    help="validate layout + wilson math without torch")
    ap.add_argument("--data-budget", type=int, default=100,
                    help="examples per language (equal-data rule)")
    ap.add_argument("--languages", default="aic,c,python")
    ap.add_argument("--model", default=DEFAULT_MODEL,
                    help="HF model id; use Qwen/Qwen2.5-Coder-3B-Instruct for speed")
    ap.add_argument("--out-dir", default="./qlora_runs")
    ap.add_argument("--install-deps", action="store_true",
                    help="pip install the QLoRA stack before running")
    args = ap.parse_args()

    if args.check:
        return check()
    rc = check()
    if rc != 0:
        return rc
    run(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
