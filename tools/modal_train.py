#!/usr/bin/env python3
"""modal_train.py - zero-friction cloud LoRA comparison runner (Modal).

Equal-data LoRA experiment: same base model, LoRA rank/alpha/epochs, matched
example budgets, trained separately on
  corpus/sft_aic.jsonl / sft_c.jsonl / sft_python.jsonl
then evaluated by ACTUALLY COMPILING AND RUNNING each candidate with the real
benchmarks/model_bench/harness.py scorers against heldout_tasks.py.

Local sanity check (no Modal, no GPU):
    python3 tools/modal_train.py --check

Run on Modal (needs `pip install modal` + `modal setup`):
    modal run tools/modal_train.py --data-budget 100
    modal run tools/modal_train.py --data-budget 200 --languages aic,c,python

ponytail: torch/trl/peft/gcc are imported only inside the Modal container, so
`--check` runs on a plain Python 3.8+ install.
"""

import argparse
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BASE_MODEL = "Qwen/Qwen2.5-Coder-7B-Instruct"
LORA_R = 16
LORA_ALPHA = 32
EPOCHS = 3
MAX_LEN = 1024           # A10G (24 GB) safe for a 7B bf16 LoRA

CORPUS = {
    "aic": os.path.join(REPO, "corpus", "sft_aic.jsonl"),
    "c": os.path.join(REPO, "corpus", "sft_c.jsonl"),
    "python": os.path.join(REPO, "corpus", "sft_python.jsonl"),
}
TEXT_KEY = {"aic": "aic", "c": "c", "python": "py"}

# Identical prompts in train_one() and evaluate(), so the adapter is scored on
# exactly the wording it was trained on.
SYSTEM_PROMPT = {
    "aic": "You are an expert AIC (AI Compiler) engineer. AIC is a bracketed "
           "S-expression prefix language and executes top-level statements "
           "directly; there is no automatic main entry point.",
    "c": "You are an expert C engineer.",
    "python": "You are an expert Python engineer.",
}
USER_TEMPLATE = (
    "Task:\n{spec}\n\n"
    "Print exactly the expected output, nothing else.\n"
    "Return ONLY the program in a fenced ```{lang} block."
)


# --------------------------------------------------------------- check mode
def check():
    """Validate the local layout without touching Modal or torch."""
    problems = []
    for lang, path in CORPUS.items():
        if not os.path.exists(path):
            problems.append(f"missing corpus: {os.path.relpath(path, REPO)}")
            continue
        rows = [json.loads(l) for l in open(path) if l.strip()]
        if not rows:
            problems.append(f"empty corpus: {path}")
            continue
        keys = set(rows[0].keys())
        need = {"task_id", "tier", "spec", TEXT_KEY[lang], "expected"}
        if not need.issubset(keys):
            problems.append(f"{os.path.basename(path)}: missing {sorted(need - keys)} "
                            f"(has {sorted(keys)})")
            continue
        print(f"[OK] {lang:<6} {len(rows):4d} records  keys={sorted(keys)}")

    for f in ("aic.py", "aic_codegen.py", "compiler.py", "lib",
              os.path.join("benchmarks", "model_bench", "heldout_tasks.py"),
              os.path.join("benchmarks", "model_bench", "harness.py")):
        if not os.path.exists(os.path.join(REPO, f)):
            problems.append(f"missing {f}")

    if problems:
        for p in problems:
            print(f"[ERR] {p}")
        return 1
    print("[OK] layout valid; run `modal run tools/modal_train.py` with Modal installed.")
    return 0


# ------------------------------------------------------------- modal app
try:
    import modal
    _HAS_MODAL = True
except ImportError:
    _HAS_MODAL = False


if _HAS_MODAL:
    app = modal.App("aic-lora-compare")

    image = (
        modal.Image.debian_slim(python_version="3.11")
        .apt_install("gcc")                      # real C compilation in evaluate()
        .pip_install("torch>=2.3", "transformers>=4.44", "datasets>=2.20",
                     "peft>=0.12", "trl>=0.11", "accelerate")
        .add_local_dir(
            REPO, remote_path="/root/repo",
            ignore=["**/.git/**", "**/__pycache__/**", "build_artifacts",
                    "aic.elf", "aic.exe", "*.so", "*.dll", "*.elf", "*.exe"])
    )

    ADAPTERS = modal.Volume.from_name("aic-lora-adapters", create_if_missing=True)
    HF_CACHE = modal.Volume.from_name("aic-hf-cache", create_if_missing=True)
    VOLUMES = {"/adapters": ADAPTERS, "/root/.cache/huggingface": HF_CACHE}

    def _score(language, code, task):
        """Compile + run + byte-compare, using the repo's real scorers."""
        sys.path.insert(0, "/root/repo/benchmarks/model_bench")
        sys.path.insert(0, "/root/repo")
        import harness
        return harness.SCORE[language](code, task)

    def _extract(text):
        """Same fenced-block rule as harness.extract_code."""
        import re
        m = re.search(r"```[a-zA-Z0-9_+-]*\n?(.*?)```", text, re.DOTALL)
        if m:
            return m.group(1).strip("\n") + "\n"
        return text.strip("\n") + "\n"

    @app.function(image=image, volumes=VOLUMES, gpu="A10G", timeout=60 * 60 * 3)
    def train_one(language: str, data_budget: int):
        import torch
        from datasets import load_dataset
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from peft import LoraConfig
        from trl import SFTConfig, SFTTrainer

        path = f"/root/repo/corpus/sft_{language}.jsonl"
        rows = [json.loads(l) for l in open(path)]
        if len(rows) < data_budget:
            return {"language": language,
                    "error": f"corpus has {len(rows)} records, budget is {data_budget}"}
        rows = rows[:data_budget]

        key = TEXT_KEY[language]
        tmp = f"/tmp/train_{language}.jsonl"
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

        tok = AutoTokenizer.from_pretrained(BASE_MODEL, trust_remote_code=True)
        if tok.pad_token is None:
            tok.pad_token = tok.eos_token
        model = AutoModelForCausalLM.from_pretrained(
            BASE_MODEL, torch_dtype=torch.bfloat16, device_map="auto",
            trust_remote_code=True)

        peft_config = LoraConfig(
            r=LORA_R, lora_alpha=LORA_ALPHA, lora_dropout=0.05,
            target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                            "gate_proj", "up_proj", "down_proj"],
            bias="none", task_type="CAUSAL_LM")

        cfg = SFTConfig(
            output_dir=f"/adapters/{language}_{data_budget}",
            num_train_epochs=EPOCHS,
            per_device_train_batch_size=1,       # A10G-safe
            gradient_accumulation_steps=8,
            gradient_checkpointing=True,
            gradient_checkpointing_kwargs={"use_reentrant": False},
            learning_rate=2e-4,
            logging_steps=5,
            save_strategy="epoch",
            report_to="none",
            max_length=MAX_LEN,
            packing=False,
            bf16=True,
        )
        trainer = SFTTrainer(model=model, args=cfg, train_dataset=raw,
                              processing_class=tok, peft_config=peft_config)
        trainer.train()
        trainer.model.save_pretrained(cfg.output_dir)
        tok.save_pretrained(cfg.output_dir)
        ADAPTERS.commit()
        return {"language": language, "budget": data_budget,
                "examples": len(rows), "adapter": cfg.output_dir}

    @app.function(image=image, volumes=VOLUMES, gpu="A10G", timeout=60 * 60 * 2)
    def evaluate(language: str, data_budget: int):
        """Generate candidates, then COMPILE + RUN them with the real scorers."""
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from peft import PeftModel

        sys.path.insert(0, "/root/repo/benchmarks/model_bench")
        sys.path.insert(0, "/root/repo")
        from heldout_tasks import TASKS

        adapter = f"/adapters/{language}_{data_budget}"
        tok = AutoTokenizer.from_pretrained(adapter, trust_remote_code=True)
        base = AutoModelForCausalLM.from_pretrained(
            BASE_MODEL, torch_dtype=torch.bfloat16, device_map="auto",
            trust_remote_code=True)
        model = PeftModel.from_pretrained(base, adapter)
        model.eval()

        results = []
        for t in TASKS:
            msg = [{"role": "system", "content": SYSTEM_PROMPT[language]},
                   {"role": "user",
                    "content": USER_TEMPLATE.format(spec=t["spec"], lang=language)}]
            ids = tok.apply_chat_template(msg, return_tensors="pt",
                                          add_generation_prompt=True).to(model.device)
            out = model.generate(ids, max_new_tokens=512, do_sample=False)
            code = _extract(tok.decode(out[0][ids.shape[1]:], skip_special_tokens=True))

            # dict(t) carries uses_file / fixed_stdin / fixed_file so the
            # harness sets up the same inputs eval_heldout.py does.
            res = _score(language, code, dict(t))
            passed = bool(res.get("ran") and res.get("output") == t["expected"])
            results.append({"task_id": t["task_id"], "pass": passed,
                            "error_category": res.get("cat", "none"),
                            "silent_wrong": res.get("silent", False),
                            "raw_output": res.get("output", ""),
                            "compiler_stderr": res.get("compiler_stderr", "")})

        ok = sum(1 for r in results if r["pass"])
        eval_path = f"/adapters/{language}_{data_budget}_eval.json"
        with open(eval_path, "w") as f:
            json.dump({"language": language, "budget": data_budget,
                       "passed": ok, "total": len(TASKS), "results": results}, f)
        ADAPTERS.commit()
        return {"language": language, "budget": data_budget,
                "heldout_passed": ok, "heldout_total": len(TASKS),
                "eval_file": eval_path}

    @app.local_entrypoint()
    def modal_entry(data_budget: int = 100, languages: str = "aic,c,python"):
        out = []
        for lang in [x.strip() for x in languages.split(",") if x.strip()]:
            if lang not in CORPUS:
                print(f"[ERR] unknown language {lang}")
                continue
            tr = train_one.remote(lang, data_budget)
            ev = evaluate.remote(lang, data_budget)
            out.append({**tr, **ev})
            print(tr, ev)
        print(f"\n=== equal-data LoRA comparison (budget={data_budget}) ===")
        for r in out:
            print(f"  {r['language']:<7} n={r.get('examples', 0):4d}  "
                  f"heldout {r.get('heldout_passed', 0)}/{r.get('heldout_total', 0)}")
else:
    app = train_one = evaluate = modal_entry = None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="validate local layout without Modal or torch")
    ap.add_argument("--data-budget", type=int, default=100)
    ap.add_argument("--languages", default="aic,c,python")
    args = ap.parse_args()

    # Always validate the local layout first; `modal run` uses the
    # local_entrypoint, so no local execution path is needed.
    rc = check()
    if rc != 0:
        return rc
    if not _HAS_MODAL:
        print("[INFO] modal is not installed here; install it to run the GPU job.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
