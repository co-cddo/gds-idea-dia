"""Smoke test for the pipeline task image: can what a task runs even be imported?

Run it inside the built image, with the image's own Python:

    docker run --rm -i --entrypoint python <image> - < task/smoke_test.py

It exists because the image holds only the base and `pipeline` dependencies, with
no Node, no CDK and no dev tools. A module that needs anything else works on a
laptop and fails only once a task starts. `--help` is not enough, because the CLI
imports its commands lazily.

Add a module to `TASK_MODULES` when a task command starts to use it.
"""

import importlib
import sys
import traceback

# Modules that `dia pipeline preflight` and the task commands run through.
TASK_MODULES = [
    "dia.chunking.embedder",
    "dia.chunking.nodes",
    "dia.chunking.semantic",
    "dia.cli",
    "dia.cli_helpers",
    "dia.extraction.batch",
    "dia.extraction.errors",
    "dia.extraction.llm",
    "dia.extraction.pricing",
    "dia.extraction.propositions",
    "dia.extraction.topics",
    "dia.extractors",
    "dia.naming",
    "dia.pipeline.batch_stage",
    "dia.pipeline.chunk_stage",
    "dia.pipeline.output_reader",
    "dia.pipeline.propositions_batch",
    "dia.pipeline.propositions_stage",
    "dia.pipeline.run_options",
    "dia.pipeline.text_stage",
    "dia.pipeline.topics_batch",
    "dia.pipeline.topics_stage",
    "dia.pipeline_ledger",
    "dia.preflight",
    "dia.remote",
    "dia.runtime_config",
    "dia.sources.access",
    "dia.sources.definitions",
    "dia.sources.document_listing",
    "dia.sources.gats_sidecars",
    "dia.sources.models",
    "dia.writers",
]


def main() -> int:
    failed = []
    for module in TASK_MODULES:
        try:
            importlib.import_module(module)
        except Exception:
            failed.append(module)
            print(f"FAIL {module}", file=sys.stderr)
            traceback.print_exc()
        else:
            print(f"ok   {module}")

    if failed:
        print(f"\n{len(failed)} of {len(TASK_MODULES)} modules cannot be imported in this image.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
