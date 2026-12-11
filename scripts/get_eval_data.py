"""Download free public data for Scout's checks into eval_data/ (kept off GitHub).

    python scripts/get_eval_data.py            # both sets
    python scripts/get_eval_data.py fit        # just the labelled resume/job pairs

Sets (from Hugging Face):
  fit     cnamuangtoun/resume-job-description-fit
          about 8,000 resume + job pairs labelled No Fit / Potential Fit / Good Fit.
          No licence is stated, so use it on your own computer only and don't share copies.
          Used by:  python -m jobhunt learn --pairs eval_data/fit/train.csv
  resumes ahmedheakl/resume-atlas (MIT licence)
          about 13,000 resumes in 43 job categories. Handy for trying Ask Scout and the
          scorer on resumes that aren't yours.

Nothing here needs an account or a key.
"""
from __future__ import annotations

import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "eval_data"
SETS = {
    "fit": ("cnamuangtoun/resume-job-description-fit", "no licence stated: local use only"),
    "resumes": ("ahmedheakl/resume-atlas", "MIT"),
}


def files(client: httpx.Client, repo: str) -> list[str]:
    r = client.get(f"https://huggingface.co/api/datasets/{repo}")
    r.raise_for_status()
    names = [s["rfilename"] for s in r.json().get("siblings", [])]
    return [n for n in names if n.lower().endswith((".csv", ".parquet", ".jsonl"))]


def fetch(client: httpx.Client, name: str) -> None:
    repo, licence = SETS[name]
    folder = OUT / name
    folder.mkdir(parents=True, exist_ok=True)
    wanted = files(client, repo)
    if not wanted:
        print(f"{name}: no data files found in {repo}")
        return
    for f in wanted:
        dest = folder / Path(f).name
        if dest.exists():
            print(f"{name}: {dest.name} already here")
            continue
        url = f"https://huggingface.co/datasets/{repo}/resolve/main/{f}"
        with client.stream("GET", url) as r:
            r.raise_for_status()
            with open(dest.with_suffix(dest.suffix + ".part"), "wb") as out:
                for chunk in r.iter_bytes(1 << 16):
                    out.write(chunk)
        dest.with_suffix(dest.suffix + ".part").rename(dest)
        print(f"{name}: saved {dest.relative_to(ROOT)} ({dest.stat().st_size // 1024:,} KB)")
    (folder / "LICENCE.txt").write_text(f"Source: https://huggingface.co/datasets/{repo}\nLicence: {licence}\n")


def main(argv: list[str]) -> int:
    names = argv or list(SETS)
    unknown = [n for n in names if n not in SETS]
    if unknown:
        print("Unknown set:", ", ".join(unknown), "| choose from", ", ".join(SETS))
        return 2
    with httpx.Client(follow_redirects=True, timeout=120, headers={"User-Agent": "scout-jobs eval"}) as client:
        for n in names:
            fetch(client, n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
