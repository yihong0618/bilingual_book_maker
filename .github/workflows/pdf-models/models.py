"""The two snapshots used by Docling's default typed-PDF pipeline in CI."""

import hashlib
import json
from pathlib import Path
import re
import sys
import time

# LayoutObjectDetectionOptions (Transformers) and TableStructureModel
# (accurate). The OCR contracts construct options, not an OCR pipeline.
# Download whole snapshots, not just the weights/configs below: Docling
# requests unfiltered snapshots, so the pinned Hub checks their entire
# trees in offline mode (including README files and the fast variant).
MODELS = {
    ("docling-project/docling-layout-heron", "main"): [
        "config.json",
        "preprocessor_config.json",
        "model.safetensors",
    ],
    ("docling-project/docling-models", "v2.3.0"): [
        "model_artifacts/tableformer/accurate/tm_config.json",
        "model_artifacts/tableformer/accurate/tableformer_accurate.safetensors",
    ],
}


def cache_key(requirements):
    # Hash the Docling family pins (not wheel hashes, platform, torch or
    # unrelated requirements) and the exact repository/revision/file list.
    pins = sorted(
        re.findall(
            r"^docling[\w-]*(?:\[.*?\])?==[^\s;]+", Path(requirements).read_text(), re.M
        )
    )
    if not pins:
        raise ValueError(f"No Docling versions in {requirements}")
    identity = json.dumps([pins, list(MODELS.items())])
    return "pdf-models-" + hashlib.sha256(identity.encode()).hexdigest()


def prepare(offline):
    from huggingface_hub import snapshot_download

    for (repo, revision), files in MODELS.items():
        print(repo, revision, flush=True)
        folder = Path(
            snapshot_download(repo, revision=revision, local_files_only=offline)
        )
        for name in files:
            path = folder / name
            if not path.is_file() or not path.stat().st_size:
                raise FileNotFoundError(path)
            if name.endswith(".json"):
                json.loads(path.read_bytes())
            print(name, path.stat().st_size, flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "key":
        print(cache_key(sys.argv[2]))
    elif sys.argv[1] == "verify":
        prepare(offline=True)
    else:
        for delay in (0, 30, 60, 120):
            time.sleep(delay)
            try:
                prepare(offline=False)
                break
            except Exception as error:
                if delay == 120:
                    raise
                print(f"Model download failed, retrying: {error}", flush=True)
