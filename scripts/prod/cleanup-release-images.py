"""Remove only unreferenced, digest-pulled PKUBA images after a successful release."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SOURCE = "https://github.com/jiumao2/PKUBA_Miniprogram"
REPOSITORY = "ghcr.io/jiumao2/pkuba-"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")


def run(*args: str) -> str:
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, text=True, timeout=30
    ).stdout.strip()


def version(tag: str) -> tuple[int, ...]:
    if not VERSION.fullmatch(tag):
        raise ValueError("invalid release tag")
    return tuple(map(int, tag[1:].split(".")))


def protected_images(root: Path, tag: str, retained: set[str]) -> set[str]:
    state = root / "state"
    if os.environ.get("PKUBA_DEPLOY_LOCK_HELD") != "1" or not os.path.samestat(
        os.fstat(int(os.environ["PKUBA_DEPLOY_LOCK_FD"])), (state / "deploy.lock").stat()
    ):
        raise ValueError("deployment lock required")
    for name in (
        "maintenance.enabled",
        "RECOVERY_REQUIRED",
        "release-transaction",
        "release-transaction-completed",
        "paired-restore-transaction",
        "paired-restore-completed",
    ):
        if (state / name).exists():
            raise ValueError("deployment not complete")

    refs: set[str] = set()

    def protect(api: str, web: str) -> None:
        for role, ref in (("api", api), ("web", web)):
            repo, _, digest = ref.partition("@")
            if repo != REPOSITORY + role or not DIGEST.fullmatch(digest):
                raise ValueError("invalid protected image reference")
            refs.add(ref)

    def protect_state(path: Path) -> str:
        if path.is_symlink() or not path.is_file():
            raise ValueError("unsafe release state")
        parser = Path(__file__).with_name("parse-release-state.sh")
        fields = run("bash", str(parser), str(path)).split("\t")
        protect(fields[3], fields[4])
        return fields[1]

    if protect_state(state / "current.env") != tag:
        raise ValueError("active release changed")
    slots = list((state / "slots").glob("*.env"))
    if len(slots) != 1 or protect_state(slots[0]) not in retained:
        raise ValueError("unverified rollback slot")

    # The caller already verified and rotated the successful pairs. Also keep
    # any concrete image references left in interrupted backup directories.
    for folder in (root / "backups").iterdir():
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("unexpected backup entry")
        complete = (folder / "SUCCESS").exists()
        old = folder / "previous-release.env"
        new = folder / "release.json"
        if complete or old.exists():
            previous = protect_state(old)
            if complete and previous not in retained:
                raise ValueError("unexpected previous release")
        if complete or new.exists():
            if new.is_symlink() or not new.is_file():
                raise ValueError("unsafe release metadata")
            release = json.loads(new.read_text(encoding="utf-8"))
            if complete and release["tag"] not in retained:
                raise ValueError("unexpected target release")
            protect(release["api_image"], release["web_image"])
    return refs


def candidates(tag: str, retained: set[str], refs: set[str]) -> list[str]:
    source = f"label=org.opencontainers.image.source={SOURCE}"
    output = run("docker", "image", "ls", "--no-trunc", "-q", "--filter", source)
    ids = sorted(set(output.splitlines()))
    if not ids:
        return []
    if not all(DIGEST.fullmatch(key) for key in ids):
        raise ValueError("invalid Docker image inventory")
    images = json.loads(run("docker", "image", "inspect", *ids))
    if sorted(image["Id"] for image in images) != ids:
        raise ValueError("image inventory changed")
    containers = run("docker", "ps", "-aq", "--no-trunc").splitlines()
    if not containers or not all(re.fullmatch(r"[a-f0-9]{64}", key) for key in containers):
        raise ValueError("invalid Docker container inventory")
    used = run("docker", "container", "inspect", "--format", "{{.Image}}", *containers).splitlines()
    if len(used) != len(containers) or not all(DIGEST.fullmatch(key) for key in used):
        raise ValueError("incomplete Docker container inventory")

    result = []
    for image in images:
        labels = (image.get("Config") or {}).get("Labels") or {}
        release = labels.get("org.opencontainers.image.version", "")
        if (
            image["Id"] in used
            or labels.get("org.opencontainers.image.source") != SOURCE
            or not re.fullmatch(
                r"[a-f0-9]{40}", labels.get("org.opencontainers.image.revision", "")
            )
            or not VERSION.fullmatch(release)
            or release in retained
            or version(release) >= version(tag)
        ):
            continue
        # containerd may report the digest itself in RepoTags. Never untag
        # named aliases, shared images or any other repository.
        digests = image.get("RepoDigests") or []
        if len(digests) != 1:
            continue
        ref = digests[0]
        repo, _, digest = ref.partition("@")
        if (
            repo in (REPOSITORY + "api", REPOSITORY + "web")
            and DIGEST.fullmatch(digest)
            and ref not in refs
            and image["RepoTags"] in (None, [], [ref])
        ):
            result.append(ref)
    return result


def main() -> None:
    root, tag, *keep = sys.argv[1:]
    retained = set(keep)
    if tag not in retained or len(retained) < 2:
        raise ValueError("missing protected release versions")
    refs = protected_images(Path(root), tag, retained)
    obsolete = candidates(tag, retained, refs)
    for ref in obsolete:
        run("docker", "image", "rm", "--no-prune", ref)
        print(f"Removed local release image {ref}", flush=True)
    print(f"PKUBA release images removed: {len(obsolete)}")


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        sys.exit(f"Image cleanup stopped ({type(exc).__name__})")
