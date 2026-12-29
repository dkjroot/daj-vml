"""Local single-24GB-GPU QLoRA SFT & Verifier-Gated Expert Iteration runner (`daj train-lora`).

Implements `vision/training.md` §§5, 6, 8:
  - Strictly offline by default (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`);
    never contacts remote model hubs unless `--allow-download` is explicitly passed.
  - Hardware & dependency preflight (`preflight_24gb_qlora`): probes physical GPU
    VRAM via `nvidia-smi`, checks Unsloth / HuggingFace PEFT+TRL / bitsandbytes /
    local `llama.cpp` converter availability, and validates local model paths.
  - Prepares complete QLoRA training workspaces (`prepare_qlora_workspace`) containing
    ChatML `sft_messages_{train,val}.jsonl`, `daj_v0.gbnf`, `qlora_24gb_config.json`,
    leakage audit, and an executable standalone Unsloth/TRL 4-bit NF4 script.
  - Verifier-gated Expert Iteration (`expert_iteration_filter`): screens model
    rollout attempts through `ToolServer` (`daj_verify`), `reject_gaming_candidate`
    (blocking contract weakening, `valid true`, and injected `check(...)`), and
    Stage 0 exact Core-hash + AST 3-shingle Jaccard (`< 0.80`) leakage checks.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from corpus import EXAMPLES, HERE, reject_gaming_candidate
from discovery import revision
from domain_core import Checker
from domain_library import Catalogue
from fmt import format_source
from parser import parse
from stdlib_lib import STDLIB_MANIFEST
from tool_server import ToolServer
from training_pipeline import (
    PIPELINE_VERSION,
    export_train_kit,
    load_stage0_benchmark_index,
    qlora_24gb_config,
    record_to_sft_messages,
    screen_candidate_leakage,
)
from tree import Diagnostic


STANDALONE_QLORA_SCRIPT = '''#!/usr/bin/env python3
"""Standalone offline 24GB-GPU 4-bit NF4 QLoRA trainer for Rust-style DAJ (`training.md` §§5–6).

Runs inside a local Linux or Windows WSL2 Ubuntu environment with `torch`,
`transformers`, `peft`, `trl`, and `bitsandbytes` (or `unsloth`) installed.
Stays 100% offline (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`) by default.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bundle", type=Path, default=Path(__file__).resolve().parent)
    ap.add_argument("--base-model", type=Path, required=True, help="Local path to base HF model weights")
    ap.add_argument("--out", type=Path, required=True, help="Output directory for LoRA adapter")
    ap.add_argument("--epochs", type=float, default=None, help="Override num_train_epochs")
    ap.add_argument("--max-steps", type=int, default=-1, help="Optional max_steps cap for smoke runs")
    ap.add_argument("--allow-download", action="store_true", help="Permit remote HF Hub access (off by default)")
    args = ap.parse_args()

    if not args.allow_download:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        if not args.base_model.exists():
            raise SystemExit(f"Offline mode requires an existing local model directory: {args.base_model}")

    cfg = json.loads((args.bundle / "qlora_24gb_config.json").read_text(encoding="utf-8"))
    train_path = args.bundle / "sft_messages_train.jsonl"
    val_path = args.bundle / "sft_messages_val.jsonl"

    import torch
    from datasets import load_dataset
    from peft import LoraConfig, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from trl import SFTConfig, SFTTrainer

    qcfg = cfg["quantization"]
    bnb = BitsAndBytesConfig(
        load_in_4bit=bool(qcfg["load_in_4bit"]),
        bnb_4bit_quant_type=qcfg["bnb_4bit_quant_type"],
        bnb_4bit_compute_dtype=torch.bfloat16 if qcfg["bnb_4bit_compute_dtype"] == "bfloat16" else torch.float16,
        bnb_4bit_use_double_quant=bool(qcfg["bnb_4bit_use_double_quant"]),
    )

    local_only = not args.allow_download
    tokenizer = AutoTokenizer.from_pretrained(str(args.base_model), local_files_only=local_only)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        str(args.base_model),
        quantization_config=bnb,
        device_map="auto",
        local_files_only=local_only,
    )
    model = prepare_model_for_kbit_training(model)

    lcfg = cfg["lora"]
    peft_cfg = LoraConfig(
        r=int(lcfg["r"]),
        lora_alpha=int(lcfg["lora_alpha"]),
        lora_dropout=float(lcfg["lora_dropout"]),
        target_modules=list(lcfg["target_modules"]),
        bias="none",
        task_type="CAUSAL_LM",
    )

    ds = load_dataset(
        "json",
        data_files={"train": str(train_path), "validation": str(val_path)},
    )

    tcfg = cfg["training"]
    epochs = float(args.epochs) if args.epochs is not None else float(tcfg["num_train_epochs"])
    sft_args = SFTConfig(
        output_dir=str(args.out),
        max_seq_length=int(tcfg["max_seq_length"]),
        per_device_train_batch_size=int(tcfg["per_device_train_batch_size"]),
        gradient_accumulation_steps=int(tcfg["gradient_accumulation_steps"]),
        learning_rate=float(tcfg["learning_rate"]),
        lr_scheduler_type=tcfg["lr_scheduler_type"],
        warmup_ratio=float(tcfg["warmup_ratio"]),
        num_train_epochs=epochs,
        max_steps=int(args.max_steps),
        gradient_checkpointing=bool(tcfg["gradient_checkpointing"]),
        bf16=torch.cuda.is_bf16_supported() if torch.cuda.is_available() else False,
        logging_steps=5,
        eval_strategy="epoch" if args.max_steps < 0 else "no",
        save_strategy="epoch" if args.max_steps < 0 else "no",
        seed=int(tcfg["seed"]),
        report_to=[],
    )

    trainer = SFTTrainer(
        model=model,
        processing_class=tokenizer,
        train_dataset=ds["train"],
        eval_dataset=ds["validation"],
        peft_config=peft_cfg,
        args=sft_args,
    )
    train_res = trainer.train()
    args.out.mkdir(parents=True, exist_ok=True)
    trainer.save_model(str(args.out))
    tokenizer.save_pretrained(str(args.out))

    manifest = {
        "format": "daj.lora_adapter.v1",
        "offline_only": local_only,
        "base_model": str(args.base_model),
        "train_sha256": sha256_file(train_path),
        "val_sha256": sha256_file(val_path),
        "train_loss": float(train_res.training_loss),
        "global_step": int(train_res.global_step),
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "cpu",
    }
    (args.out / "adapter_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\\n",
        encoding="utf-8",
        newline="\\n",
    )
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _probe_nvidia_gpus() -> list[dict[str, Any]]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return []
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    gpus = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3:
            try:
                total_mib = int(float(parts[1]))
                free_mib = int(float(parts[2]))
            except ValueError:
                continue
            gpus.append({
                "name": parts[0],
                "total_mib": total_mib,
                "free_mib": free_mib,
                "fits_7b_qlora": total_mib >= 12000,
                "fits_14b_qlora": total_mib >= 22000,
            })
    return gpus


def preflight_24gb_qlora(*, local_model_path: Path | None = None) -> dict[str, Any]:
    """Inspect local hardware, offline Python QLoRA stack, and optional local base model directory."""
    packages = {
        pkg: bool(importlib.util.find_spec(pkg))
        for pkg in ("torch", "transformers", "datasets", "peft", "trl", "bitsandbytes", "unsloth")
    }
    gpus = _probe_nvidia_gpus()
    has_24gb_gpu = any(g["fits_14b_qlora"] for g in gpus)
    python_qlora_ready = all(packages[k] for k in ("torch", "transformers", "datasets", "peft", "trl", "bitsandbytes"))

    home = Path.home()
    llama_cpp_candidates = [
        home / "llama.cpp" / "convert_lora_to_gguf.py",
        home / "llama.cpp" / "build-3090-cuda" / "bin" / "llama-server.exe",
        home / "llama.cpp" / "build" / "bin" / "llama-server",
    ]
    found_llama_tools = [str(p) for p in llama_cpp_candidates if p.exists()]

    model_status: dict[str, Any] = {"provided": local_model_path is not None, "valid_local_dir": False}
    if local_model_path is not None:
        mp = Path(local_model_path)
        has_cfg = mp.is_dir() and (mp / "config.json").is_file()
        has_weights = mp.is_dir() and (
            any(mp.glob("*.safetensors")) or any(mp.glob("*.bin"))
        )
        model_status.update(
            path=str(mp),
            exists=mp.exists(),
            has_config_json=has_cfg,
            has_weights=has_weights,
            valid_local_dir=bool(has_cfg and has_weights),
        )

    return {
        "offline_enforced": True,
        "platform": sys.platform,
        "wsl2_recommended_on_windows": sys.platform == "win32",
        "gpus": gpus,
        "has_24gb_class_gpu": has_24gb_gpu,
        "python_packages": packages,
        "python_qlora_ready": python_qlora_ready,
        "llama_cpp_tools": found_llama_tools,
        "base_model": model_status,
        "ready_to_train_in_current_python": bool(
            python_qlora_ready
            and (not local_model_path or model_status["valid_local_dir"])
            and bool(gpus)
        ),
    }


def prepare_qlora_workspace(
    out_dir: Path,
    *,
    near_dup_threshold: float = 0.80,
    manifests: list[Path] | None = None,
) -> dict[str, Any]:
    """Export the 7-kind dataset, ChatML SFT files, GBNF grammar, and standalone 24GB QLoRA trainer script."""
    out_dir = Path(out_dir)
    audit = export_train_kit(out_dir, near_dup_threshold=near_dup_threshold, manifests=manifests)

    script_path = out_dir / "train_qlora_24gb.py"
    script_path.write_text(STANDALONE_QLORA_SCRIPT, encoding="utf-8", newline="\n")

    wsl_sh = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
        'BASE_MODEL="${1:?Usage: ./run_qlora_local.sh /path/to/local/Qwen2.5-Coder-7B-Instruct [out_adapter_dir]}"\n'
        'OUT_DIR="${2:-$BUNDLE_DIR/adapter_out}"\n'
        "export HF_HUB_OFFLINE=1\n"
        "export TRANSFORMERS_OFFLINE=1\n"
        'python3 "$BUNDLE_DIR/train_qlora_24gb.py" --bundle "$BUNDLE_DIR" --base-model "$BASE_MODEL" --out "$OUT_DIR"\n'
    )
    (out_dir / "run_qlora_local.sh").write_text(wsl_sh, encoding="utf-8", newline="\n")

    preflight = preflight_24gb_qlora()
    (out_dir / "preflight.json").write_text(
        json.dumps(preflight, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {
        "workspace": str(out_dir),
        "audit": audit,
        "preflight": preflight,
        "files": sorted(p.name for p in out_dir.iterdir() if p.is_file()),
    }


def expert_iteration_filter(
    rollouts: list[dict[str, Any]],
    *,
    existing_core_hashes: set[str] | None = None,
    near_dup_threshold: float = 0.80,
    model_id: str = "local-adapter",
) -> dict[str, Any]:
    """Screen model-generated rollout candidates for Expert Iteration (`training.md` §5 step 2).

    Each rollout entry expects:
      - `name`: target function name
      - `spec`: fixed approved DAJ specification
      - `candidate`: model-generated DAJ implementation
      - `catalogue`: optional path to `.toml` or `.daj` catalogue
      - `interface_context`: optional body-free interface string

    Admits a rollout ONLY if:
      1. `reject_gaming_candidate(spec, candidate)` passes (contract intact, no `valid true`
         weakening, no injected runtime `check(...)` on guaranteed/notrap contracts),
      2. `screen_candidate_leakage(candidate, stage0_bench)` passes (neither exact Stage 0
         Core ID nor AST 3-shingle Jaccard `>= 0.80`),
      3. `ToolServer.call_tool("daj_verify", ...)` returns `status == "verified"`, AND
      4. Its canonical Core hash (`revision(fn)`) is novel.
    """
    bench = load_stage0_benchmark_index(k=3)
    seen = set(existing_core_hashes or ())
    accepted_records: list[dict[str, Any]] = []
    accepted_sft: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for idx, item in enumerate(rollouts):
        name = str(item["name"])
        spec_src = str(item["spec"])
        cand_raw = str(item["candidate"])
        cat_arg = item.get("catalogue")

        try:
            canon_spec = format_source(spec_src)
            canon_cand = format_source(cand_raw)
        except Diagnostic as exc:
            rejected.append({"index": idx, "name": name, "reason": f"syntax_or_format:{exc.code}"})
            continue

        ok_gaming, gaming_reason = reject_gaming_candidate(canon_spec, canon_cand)
        if not ok_gaming:
            rejected.append({"index": idx, "name": name, "reason": f"gaming:{gaming_reason}"})
            continue

        leak = screen_candidate_leakage(canon_cand, bench, near_dup_threshold=near_dup_threshold)
        if leak["leaked"]:
            rejected.append({
                "index": idx,
                "name": name,
                "reason": f"benchmark_leakage:{leak['reason']}",
                "matched_task": leak["matched_task"],
            })
            continue

        cat_path = Path(cat_arg) if cat_arg else None
        use_lib = None
        if cat_path is not None and cat_path.suffix == ".toml":
            if cat_path.resolve() not in {
                STDLIB_MANIFEST.resolve(),
                (HERE / "trading" / "trading.toml").resolve(),
                (HERE / "bootstrap" / "bootstrap.toml").resolve(),
            }:
                use_lib = EXAMPLES / "library.toml"
        srv = ToolServer(default_catalogue=cat_path, default_library=use_lib)
        verdict = srv.call_tool("daj_verify", {
            "source": canon_cand,
            "against": canon_spec,
            **({"catalogue": str(cat_path)} if cat_path else {}),
        })
        if verdict.get("status") != "verified":
            rejected.append({
                "index": idx,
                "name": name,
                "reason": "verification_failed",
                "verdict_status": verdict.get("status"),
                "issue": verdict.get("issue"),
            })
            continue

        cat_obj = Catalogue.load(cat_path) if cat_path else None
        types = dict(cat_obj.types) if cat_obj else {}
        headers = {k: f for k, f in cat_obj.functions.items()} if cat_obj else {}
        ctx = cat_obj.ctx if cat_obj else None
        fn_ast = next(c for c in parse(canon_cand, domain=True).children if c.tag in ("fn", "kernel"))
        core_hash = (
            revision(Checker(types, headers, ctx=ctx).function(fn_ast))
            if fn_ast.tag == "fn"
            else hashlib.sha256(canon_cand.encode("utf-8")).hexdigest()
        )
        if core_hash in seen:
            rejected.append({"index": idx, "name": name, "reason": "duplicate_core_hash", "core_hash": core_hash})
            continue

        seen.add(core_hash)
        rec = {
            "format": "daj.train.v2",
            "kind": "spec_to_impl",
            "name": name,
            "core_hash": core_hash,
            "manifest": cat_path.name if cat_path else "standalone",
            "interface_context": str(item.get("interface_context", "")),
            "spec": canon_spec,
            "target": canon_cand,
            "origin": f"expert_iteration:{model_id}",
            "toolchain": PIPELINE_VERSION,
            "licence": "MIT-or-Apache-2.0-verified-rollout",
        }
        accepted_records.append(rec)
        accepted_sft.append(record_to_sft_messages(rec))

    return {
        "evaluated": len(rollouts),
        "accepted_count": len(accepted_records),
        "rejected_count": len(rejected),
        "accepted_records": accepted_records,
        "accepted_sft": accepted_sft,
        "rejected": rejected,
    }


def run_qlora_sft(
    bundle_dir: Path,
    base_model_path: Path,
    out_dir: Path,
    *,
    epochs: float | None = None,
    max_steps: int = -1,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Execute the standalone 4-bit NF4 QLoRA trainer subprocess locally."""
    if not allow_download:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
    pre = preflight_24gb_qlora(local_model_path=base_model_path)
    if not allow_download and not pre["base_model"]["valid_local_dir"]:
        raise ValueError(
            f"Local base model directory {base_model_path} is missing config.json or weights "
            "(offline mode refuses remote downloads)."
        )
    if not pre["python_qlora_ready"]:
        missing = [k for k, ok in pre["python_packages"].items() if not ok and k != "unsloth"]
        raise RuntimeError(
            f"Current Python environment is missing QLoRA packages {missing}; "
            f"run {bundle_dir / 'run_qlora_local.sh'} inside your local WSL2/Linux PyTorch environment."
        )
    cmd = [
        sys.executable,
        str(Path(bundle_dir) / "train_qlora_24gb.py"),
        "--bundle",
        str(bundle_dir),
        "--base-model",
        str(base_model_path),
        "--out",
        str(out_dir),
        "--max-steps",
        str(max_steps),
    ]
    if epochs is not None:
        cmd.extend(["--epochs", str(epochs)])
    if allow_download:
        cmd.append("--allow-download")
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"QLoRA training failed (exit {proc.returncode}):\n{proc.stderr or proc.stdout}")
    return json.loads((Path(out_dir) / "adapter_manifest.json").read_text(encoding="utf-8"))


def command(args) -> int:
    if args.preflight:
        print(json.dumps(preflight_24gb_qlora(local_model_path=args.base_model), indent=2))
        return 0
    if args.expert_filter:
        rollouts = json.loads(Path(args.expert_filter).read_text(encoding="utf-8"))
        rep = expert_iteration_filter(rollouts, model_id=args.model_id)
        if args.out:
            out_p = Path(args.out)
            if out_p.exists():
                raise FileExistsError(out_p)
            out_p.write_text(
                "\n".join(json.dumps(r, sort_keys=True) for r in rep["accepted_sft"]) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        print(json.dumps({k: v for k, v in rep.items() if k not in {"accepted_records", "accepted_sft"}}, indent=2))
        return 0
    if not args.out:
        print(json.dumps(preflight_24gb_qlora(local_model_path=args.base_model), indent=2))
        return 0
    ws = prepare_qlora_workspace(args.out)
    if args.train:
        if not args.base_model:
            raise ValueError("--train requires --base-model pointing to a local HF checkpoint directory")
        adapter_dir = Path(args.out) / "adapter_out"
        ws["trained_adapter"] = run_qlora_sft(
            args.out,
            args.base_model,
            adapter_dir,
            epochs=args.epochs,
            max_steps=args.max_steps,
            allow_download=args.allow_download,
        )
    print(json.dumps(ws, indent=2))
    return 0
