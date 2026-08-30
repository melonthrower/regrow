from .adb import AdbClient, preflight_device
from .contracts import (
    DeviceGuardError,
    DeviceIdentity,
    ManifestError,
    SeedContext,
    SeedManifest,
    StageResult,
)
from .cli import main
from .manifest_v1 import (
    DEFAULT_MANIFEST,
    build_seed_plan,
    canonical_manifest_digest,
    load_manifest,
)
from .shared_v1 import apply_seed, load_snapshot, save_snapshot, verify_seed


load_v1_manifest = load_manifest
build_v1_plan = build_seed_plan
apply_v1_seed = apply_seed
verify_v1_seed = verify_seed


__all__ = [
    "DEFAULT_MANIFEST", "AdbClient", "DeviceGuardError", "DeviceIdentity",
    "ManifestError", "SeedContext", "SeedManifest", "StageResult",
    "apply_seed", "apply_v1_seed", "build_seed_plan", "build_v1_plan",
    "canonical_manifest_digest", "load_manifest", "load_snapshot",
    "load_v1_manifest", "main", "preflight_device", "save_snapshot",
    "verify_seed", "verify_v1_seed",
]
