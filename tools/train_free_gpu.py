#!/usr/bin/env python3
"""train_free_gpu.py - equal-data QLoRA comparison on free 16 GB T4 GPUs.

Target: Google Colab / Kaggle (Linux x86-64, Tesla T4, no credit card).
Same experiment as tools/modal_train.py, retargeted to Turing hardware:

  * 4-bit NF4 QLoRA (`load_in_4bit`, double quant, fp16 compute) so a 7B model
    fits ~8-10 GB peak on a 16 GB T4.
  * `fp16=True`, never `bf16` - T4 (Turing, sm_75) has no native bf16.
  * batch 1 / grad-accum 8 / gradient checkpointing / max_length 1024.
  * Evaluation is REAL: candidates are compiled and executed through
    benchmarks/model_bench/harness.py SCORE[lang] against heldout_tasks.py,
    with the same uses_file / fixed_stdin setup eval_heldout.py uses.

Quick start in a fresh Colab/Kaggle notebook:
    !pip install -q bitsandbytes peft trl accelerate datasets
    !git clone https://github.com/wintersunone/AIC1 && cd AIC1
    !python3 tools/train_free_gpu.py --data-budget 100

Local sanity check (no torch / bitsandbytes needed):
    python3 tools/train_free_gpu.py --check

ponytail: torch/transformers/peft/trl/bitsandbytes are imported lazily inside
the training and eval paths, so --check runs on a plain Python 3.8+ install.
"""

import argparse
import json
import math
import os
import subprocess
import sys

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)
sys.path.insert(0, TOOLS)

# Reuse the exact prompts / corpus map / text-key mapping from modal_train so
# train and eval wording cannot drift apart. Importing this module is safe
# without modal installed (it guards the modal app behind try/except).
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

    # The non-trivial math needs one runnable assertion.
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
    from peft import LoraConfig, prepare_model_for_kbit_training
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

    # 4-bit NF4: the only way a 7B fits a 16 GB T4 with optimizer + activations.
    bnb = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.float16,
        bnb_4bit_use_double_quant=True,
    )
    model = AutoModelForCausalLM.from_pretrained(
        model_name, quantization_config=bnb, device_map="auto",
        torch_dtype=torch.float16, trust_remote_code=True)
    model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)

    peft_config = LoraConfig(
        r=LORA_R, lora_alpha=LORA_ALPHA, lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"],
        bias="none", task_type="CAUSAL_LM")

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
        fp16=True,              # T4: fp16 only, never bf16
    )
    # trl renamed max_seq_length -> max_length; accept whichever exists.
    try:
        cfg = SFTConfig(max_length=MAX_LEN, **cfg_kwargs)
    except TypeError:
        cfg = SFTConfig(max_seq_length=MAX_LEN, **cfg_kwargs)

    trainer = SFTTrainer(model=model, args=cfg, train_dataset=raw,
                          processing_class=tok, peft_config=peft_config)
    trainer.train()
    trainer.model.save_pretrained(adapter_dir)
    tok.save_pretrained(adapter_dir)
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
    base = AutoModelForCausalLM.from_pretrained(
        model_name, quantization_config=bnb, device_map="auto",
        torch_dtype=torch.float16, trust_remote_code=True)
    model = PeftModel.from_pretrained(base, adapter_dir)
    model.eval()
    device = next(model.parameters()).device

    results = []
    for t in TASKS:
        msg = [{"role": "system", "content": SYSTEM_PROMPT[language]},
               {"role": "user",
                "content": USER_TEMPLATE.format(spec=t["spec"], lang=language)}]
        ids = tok.apply_chat_template(
            msg, return_tensors="pt", add_generation_prompt=True).to(device)
        with torch.no_grad():
            out = model.generate(ids, max_new_tokens=512, do_sample=False)
        text = tok.decode(out[0][ids.shape[1]:], skip_special_tokens=True)
        code = harness.extract_code(text)

        # dict(t) carries uses_file / fixed_stdin / fixed_file so the harness
        # prepares exactly the inputs eval_heldout.py uses.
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

    ok = sum(1 for r in results if r["pass"])
    payload = {"language": language, "budget": data_budget, "model": model_name,
               "passed": ok, "total": len(TASKS), "results": results}
    path = os.path.join(out_dir, "results_qlora_%d_%s.json" % (data_budget, language))
    with open(path, "w") as f:
        json.dump(payload, f, indent=2)
    return {"language": language, "heldout_passed": ok,
            "heldout_total": len(TASKS), "eval_file": path}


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
        silent = sum(1 for x in r.get("results", []) if x.get("silent_wrong"))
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
    summary_path = os.path.join(args.out_dir, "summary_qlora_%d.json" % args.data_budget)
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
