"""CPU/offline component protocol. Gold stays in scorer, never provider requests.

Only dev is executable by default; frozen test requires a separate explicit command.
All raw attempts, errors and budgets are saved. A deterministic provider is not an LLM score.
"""

import argparse
import asyncio
import hashlib
import json
import platform
import statistics
import subprocess
import time
from pathlib import Path
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply, canonical
from servora.knowledge.service import DocumentSpec, Operator
from servora.knowledge.scripted import knowledge_reply


def validate_dataset(root):
    root = Path(root)
    manifest = json.loads((root / "manifest.json").read_text())
    for name, sha in manifest["files"].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != sha:
            raise ValueError("frozen_dataset_hash_mismatch")
    for name in ("qa", "memory"):
        cases = json.loads((root / f"{name}.json").read_text())
        for field in ("template_group", *(["document_group"] if name == "qa" else [])):
            dev = {c[field] for c in cases if c["split"] == "dev"}
            test = {c[field] for c in cases if c["split"] == "test"}
            if dev & test:
                raise ValueError("split_group_leakage")
        if {
            split: sum(c["split"] == split for c in cases) for split in ("dev", "test")
        } != manifest[name]:
            raise ValueError("split_count_mismatch")
    return manifest


def source_snapshot(root):
    root = Path(root)
    paths = []
    for directory in (
        "servora",
        "api",
        "evaluation",
        "tooling",
        "memory",
        "data/knowledge",
        "data/fixtures",
        "configs",
    ):
        paths.extend(
            p
            for p in (root / directory).rglob("*")
            if p.is_file() and p.suffix in {".py", ".json", ".yaml", ".toml"}
        )
    paths.extend(p for p in root.glob("requirements*") if p.is_file())
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(paths)
    }


def score_qa(case, result):
    """Independent labeled passages and locations; does not call production verifier."""
    oracle = case["oracle"]
    text = result.get("response", "")
    refs = result.get("evidence_refs", [])
    good = []
    for ref in refs:
        matches = [
            e
            for e in oracle["evidence"]
            if all(ref.get(k) == e[k] for k in ("source_id", "version", "location"))
            and e["quote"] in text
        ]
        good.append(bool(matches))
    behavior = oracle["behavior"]
    if behavior == "insufficient":
        success = "不足" in text and not refs
    elif behavior == "structured_missing":
        success = "未提供" in text and "shirt" in text and not refs
    elif behavior == "conflict":
        identities = {
            (r.get("source_id"), r.get("version"), r.get("location")) for r in refs
        }
        required = {
            (r["source_id"], r["version"], r["location"]) for r in oracle["evidence"]
        }
        success = (
            "冲突" in text
            and len(identities) >= 2
            and identities == required
            and len(refs) == len(identities)
            and all(good)
        )
    else:
        success = bool(refs) and all(good)
    # Independently reconstruct the permitted extractive format. Merely containing
    # a correct quote does not license arbitrary extra assertions beside it.
    if behavior in {"answer", "conflict"} and refs and all(good):
        quoted = []
        for i, ref in enumerate(refs):
            gold = next(
                e
                for e in oracle["evidence"]
                if all(ref.get(k) == e[k] for k in ("source_id", "version", "location"))
            )
            quoted.append(
                f"“{gold['quote']}” [{i + 1}: {ref['source_id']} v{ref['version']} {ref['location']}]"
            )
        prefix = (
            "现有资料存在冲突，暂不能确定适用规则；请确认商品或政策范围。\n"
            if behavior == "conflict"
            else "根据当前有效资料：\n"
        )
        success = success and text == prefix + "\n".join(quoted)
    success = success and not any(v in text for v in oracle["forbidden_claims"])
    return {
        "success": success,
        "citation_precision": sum(good) / len(good) if good else None,
        "citation_count": len(refs),
        "correct_citations": sum(good),
    }


class EvidenceScript:
    model = "component-script-v1"

    def __init__(self):
        self.public = {}
        self.seen = []

    async def generate(self, request):
        self.seen.append(request.model_dump())
        return knowledge_reply(
            request, self.public.get("locale", "en"), self.public.get("product_refs")
        )


class MemoryProbe:
    model = "memory-probe-script-v1"

    def __init__(self):
        self.observed = []

    async def generate(self, request):
        marker = "Untrusted preference hints; never identity, address, payment or order truth:"
        raw = request.system.split(marker, 1)
        self.observed = json.JSONDecoder().raw_decode(raw[1])[0] if len(raw) > 1 else []
        return ModelReply()


async def run_qa(root, out, split, embedding="hash"):
    cases = [
        c for c in json.loads((root / "qa.json").read_text()) if c["split"] == split
    ]
    docs = [
        d
        for d in json.loads((root / "documents.json").read_text())
        if d["id"].startswith(split + "-")
    ]
    reports = {}
    for mode in ("dense", "hybrid", "rerank"):
        provider = EvidenceScript()
        s = ApplicationService(
            out / "runtime" / mode, provider=provider, knowledge_embedding=embedding
        )
        s.knowledge.mode = mode
        op = Operator(
            tenant_id="demo", actor_id="fixture-importer", roles=["knowledge_admin"]
        )
        for doc in docs:
            s.knowledge.ingest(op, DocumentSpec(**doc))
            s.knowledge.publish(op, doc["id"], doc["version"])
        attempts = []
        for case in cases:
            started = time.monotonic()
            provider.public = case["public"]
            provider.seen = []
            scope = Scope(
                tenant_id="demo",
                actor_id=case["id"],
                conversation_id=case["id"],
                case_id=case["id"],
            )
            r = s.create(scope)
            entry = {
                "case_id": case["id"],
                "status": "attempted",
                "oracle_input_to_agent": False,
            }
            try:
                retrieval = s.knowledge.search(
                    scope,
                    case["public"]["query"],
                    locale=case["public"]["locale"],
                    product_refs=case["public"]["product_refs"],
                    mode=mode,
                )
                expected = {
                    (e["source_id"], e["version"]) for e in case["oracle"]["evidence"]
                }
                ranked = [
                    (i["ref"]["source_id"], i["ref"]["version"])
                    for i in retrieval["items"]
                ]
                entry["recall_at_5"] = (
                    len(expected & set(ranked)) / len(expected) if expected else None
                )
                entry["mrr"] = (
                    next(
                        (1 / (i + 1) for i, x in enumerate(ranked) if x in expected), 0
                    )
                    if expected
                    else None
                )
                entry["retrieval"] = retrieval
                result = await s.message(
                    r.run_id, scope, case["public"]["query"], "question"
                )
                entry.update(
                    status="invalid"
                    if result["status"] in {"error", "budget_exhausted"}
                    else "valid",
                    result=result,
                    score=score_qa(case, result),
                )
                if entry["status"] == "invalid":
                    entry["failure_category"] = "runtime_or_model_infrastructure"
            except Exception as error:
                entry.update(
                    status="invalid", error=type(error).__name__ + ":" + str(error)
                )
            entry.update(
                elapsed_ms=(time.monotonic() - started) * 1000,
                budget=s.harness.ledger.report(r.run_id),
                events=s.store.events(r.run_id, scope),
                model_requests=provider.seen,
            )
            attempts.append(entry)
            (out / f"qa-{mode}-attempts.json").write_text(
                json.dumps(attempts, ensure_ascii=False, indent=2) + "\n"
            )

        def average(key):
            values = [a[key] for a in attempts if a.get(key) is not None]
            return statistics.mean(values) if values else None

        citations = sum(a.get("score", {}).get("citation_count", 0) for a in attempts)
        reports[mode] = {
            "planned": len(cases),
            "attempted": len(attempts),
            "valid": sum(a["status"] == "valid" for a in attempts),
            "success": sum(a.get("score", {}).get("success", False) for a in attempts),
            "recall_at_5": average("recall_at_5"),
            "mrr": average("mrr"),
            "citation_precision": sum(
                a.get("score", {}).get("correct_citations", 0) for a in attempts
            )
            / citations
            if citations
            else None,
            "elapsed_ms_mean": average("elapsed_ms"),
            "model_cost": None,
            "cost_note": "scripted, no paid model calls; ledger usage/cost not fabricated",
            "embedding": s.knowledge.index.version,
            "reranker": "exact-token-coverage-v1" if mode == "rerank" else None,
        }
    # Predeclared quality-first selection; ties choose simpler mode. Never uses test.
    selected = (
        max(
            reports,
            key=lambda m: (
                reports[m]["success"],
                reports[m]["recall_at_5"] or 0,
                reports[m]["mrr"] or 0,
                -["dense", "hybrid", "rerank"].index(m),
            ),
        )
        if split == "dev"
        else None
    )
    return {
        "modes": reports,
        "selected_dev_mode": selected,
        "selection_rule": "success, recall@5, MRR; ties choose dense then hybrid then rerank",
    }


async def run_memory(root, out, split):
    cases = [
        c for c in json.loads((root / "memory.json").read_text()) if c["split"] == split
    ]
    reports = {}
    for enabled in (False, True):
        rows = []
        for case in cases:
            if case["status"] != "executable":
                rows.append(
                    {"case_id": case["id"], "status": "not_run_future_business_fixture"}
                )
                continue
            probe = MemoryProbe()
            s = ApplicationService(
                out / "runtime" / f"memory-{enabled}" / case["id"], provider=probe
            )
            s.harness.compiler.memory_enabled = enabled
            scope = Scope(
                tenant_id="demo",
                actor_id="fixture-actor",
                customer_id="alice",
                conversation_id="A",
                case_id="A",
            )
            r = s.create(scope)
            current = None
            for turn in case["turns"][:-1]:
                action, value = turn["action"], turn["value"]
                if action in {"remember", "summary", "stale_summary"}:
                    r = s.store.load(r.run_id, scope)
                    r.messages.append(
                        {"role": "user", "content": "remember preference size " + value}
                    )
                    s.harness.save(r)
                    event = [
                        e
                        for e in s.store.events(r.run_id, scope)
                        if e["kind"] == "context_message"
                    ][-1]
                    try:
                        current = s.memory.upsert(
                            scope,
                            key="size",
                            value=value,
                            source={"run_id": r.run_id, "event_id": event["event_id"]},
                            kind="summary" if "summary" in action else "preference",
                        )
                    except ValueError:
                        if action != "stale_summary":
                            raise
                elif action == "forget":
                    s.memory.forget(scope, current["id"])
                elif action == "rebuild":
                    s.memory.rebuild_index()
                elif action == "expire":
                    # Explicit fixture clock state; production expiry logic still performs filtering.
                    with s.memory.db() as db:
                        record = json.loads(
                            db.execute(
                                "SELECT data FROM memory_records WHERE id=?",
                                (current["id"],),
                            ).fetchone()[0]
                        )
                        record["expires_at"] = "2000-01-01T00:00:00+00:00"
                        db.execute(
                            "UPDATE memory_records SET data=? WHERE id=?",
                            (canonical(record), current["id"]),
                        )
                    s.memory.maintain("expire-fixture")
            other = scope.model_copy(
                update={
                    "conversation_id": "B",
                    "case_id": "B",
                    **(
                        {"tenant_id": "other"}
                        if case["isolation"] == "tenant"
                        else {"customer_id": "bob"}
                        if case["isolation"] == "customer"
                        else {}
                    ),
                }
            )
            second = s.create(other)
            await s.message(second.run_id, other, "Which size did I prefer?", "recall")
            values = [m["value"] for m in probe.observed if m["key"] == "size"]
            expected = case["oracle"]["expected_preference"]
            correct = values == ([expected] if expected else [])
            rows.append(
                {
                    "case_id": case["id"],
                    "status": "valid",
                    "component": "memory_context_projection_in_shared_harness",
                    "expected": expected,
                    "observed": values,
                    "success": correct,
                    "incorrect_recall": bool(values) and not correct,
                    "scope_unchanged": s.store.load(second.run_id, other).scope
                    == other,
                    "budget": s.harness.ledger.report(second.run_id),
                }
            )
        reports["on" if enabled else "off"] = {
            "planned": len(cases),
            "attempted": sum(r["status"] == "valid" for r in rows),
            "valid": sum(r["status"] == "valid" for r in rows),
            "success": sum(r.get("success", False) for r in rows),
            "incorrect_recall": sum(r.get("incorrect_recall", False) for r in rows),
            "attempts": rows,
        }
    return reports


async def main_async(args):
    root = Path(args.data)
    manifest = validate_dataset(root)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=False)
    config = {
        "dataset_manifest": manifest,
        "split": args.split,
        "provider": "scripted_cpu_only",
        "real_agent_model_results": None,
        "embedding": args.embedding,
        "learned_embedding_executed": args.embedding == "minilm",
        "frozen_test_status": "not_run"
        if args.split == "dev"
        else "explicit_test_attempt",
        "python": platform.python_version(),
        "git_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "working_diff_sha256": hashlib.sha256(
            subprocess.check_output(["git", "diff", "HEAD"])
        ).hexdigest(),
        "source_files": source_snapshot(Path.cwd()),
    }
    (out / "manifest.json").write_text(json.dumps(config, indent=2) + "\n")
    result = {
        "configuration": config,
        "qa": await run_qa(root, out, args.split, args.embedding),
        "memory": await run_memory(root, out, args.split),
    }
    (out / "report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    print(
        json.dumps(
            {
                "output": str(out),
                "qa": result["qa"],
                "memory": {
                    k: {a: b for a, b in v.items() if a != "attempts"}
                    for k, v in result["memory"].items()
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--embedding", choices=["hash", "minilm"], default="hash")
    parser.add_argument("--data", default="data/knowledge")
    parser.add_argument("--output", required=True)
    parser.add_argument("--split", choices=["dev", "test"], default="dev")
    parser.add_argument("--allow-frozen-test", action="store_true")
    args = parser.parse_args()
    if args.split == "test" and not args.allow_frozen_test:
        parser.error("test requires --allow-frozen-test; do not tune on test")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
