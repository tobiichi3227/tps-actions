"""Convert TPS problems with tps2toj and add / update them on TOJ, keeping the label -> pro_id mapping.

ACTION is add, update, or update-pdf (only replace the statement PDF p<label>/statement/index.pdf;
no conversion, tps2toj is not needed).

Configured by environment variables (see action.yml):
    ACTION, PROBLEMS, TPS2TOJ_DIR, MAPPING_FILE, STATUS, TOJ_URL, TOJ_MAIL, TOJ_PASSWORD

Run from the repository root (the workspace): it converts p<label>/ with tps2toj, reads
p<label>/problem.json for the problem title and reads / writes MAPPING_FILE.
"""

import glob
import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests
from toj_problem import PROBLEM_TYPES, STATUS_HIDDEN, STATUSES, TojClient, TojError

NAME_MAX = 64  # services.pro.ProConst.NAME_MAX


def error(msg: str) -> None:
    print("::error::" + msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"), flush=True)


def convert(label: str, tps2toj_dir: str, out_dir: str) -> str:
    """Run tps2toj on p<label>/ and return the path of the produced .tar.xz."""
    problem_dir = f"p{label}"
    if not os.path.isdir(problem_dir):
        raise TojError(f"Problem directory {problem_dir}/ not found")

    # tps2toj writes <out>_<timestamp>.tar.xz next to the given output path
    result = subprocess.run(
        [sys.executable, os.path.join(tps2toj_dir, "tps2toj.py"), problem_dir, os.path.join(out_dir, problem_dir), "--no-progress"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    print(result.stdout, end="", flush=True)
    packages = glob.glob(os.path.join(out_dir, "*.tar.xz"))
    if result.returncode != 0 or len(packages) != 1:
        raise TojError(f"tps2toj failed to convert {problem_dir} (exit code {result.returncode})")
    return packages[0]


def problem_name(label: str):
    """Title of problem p<label> from its problem.json (None when it has neither title nor name)."""
    try:
        with open(f"p{label}/problem.json", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    name = (data.get("title") or data.get("name") or "").strip()
    return name[:NAME_MAX] or None


def load_mapping(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return {str(k): int(v) for k, v in json.load(f).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as exc:
        raise TojError(f"Cannot read {path}: {exc}") from exc


def save_mapping(path: str, mapping: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(mapping.items())), f, indent=2, ensure_ascii=False)
        f.write("\n")


def write_summary(rows: list) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write("| Problem | TOJ pro_id | Result |\n|---|---|---|\n")
        for label, pro_id, result in rows:
            f.write(f"| {label} | {pro_id if pro_id is not None else '-'} | {result} |\n")


def main() -> int:
    action = os.environ.get("ACTION", "")
    if action not in ("add", "update", "update-pdf"):
        error(f"action must be 'add', 'update' or 'update-pdf', got {action!r}")
        return 1

    labels = os.environ.get("PROBLEMS", "").split()
    if not labels:
        error("No problem selected")
        return 1

    status_name = os.environ.get("STATUS", "").strip().lower()
    if status_name in ("", "default"):
        status = None
    elif status_name in STATUSES:
        status = STATUSES[status_name]
    else:
        error(f"Invalid status {status_name!r}, expected online, contest or hidden")
        return 1

    if action == "update-pdf" and status is not None:
        print("::warning::status is ignored by update-pdf", flush=True)
        status = None

    tps2toj_dir = os.environ.get("TPS2TOJ_DIR", "tps2toj")
    mapping_file = os.environ.get("MAPPING_FILE", ".toj.json")

    try:
        mapping = load_mapping(mapping_file)
        client = TojClient(os.environ["TOJ_URL"])
        client.sign_in(os.environ["TOJ_MAIL"], os.environ["TOJ_PASSWORD"])
    except (TojError, OSError, requests.RequestException) as exc:
        error(str(exc))
        return 1
    print("Signed in", flush=True)

    rows = []
    for label in labels:
        pro_id = mapping.get(label)
        print(f"== {action} problem {label}", flush=True)
        try:
            # Check the mapping before the (slow) conversion
            if action == "add" and pro_id is not None:
                raise TojError(f"{label} is already mapped to TOJ problem #{pro_id} in {mapping_file}, use update")
            if action != "add" and pro_id is None:
                raise TojError(f"{label} has no TOJ pro_id in {mapping_file}, run add first")

            if action == "update-pdf":
                pdf = f"p{label}/statement/index.pdf"
                if not os.path.isfile(pdf):
                    raise TojError(f"{pdf} not found (build the PDF first)")
                client.apply_pdf(pro_id, pdf)
                rows.append((label, pro_id, "OK"))
                continue

            # Convert before creating anything on TOJ so a conversion failure leaves no orphan problem.
            with tempfile.TemporaryDirectory() as out_dir:
                package = convert(label, tps2toj_dir, out_dir)

                if action == "add":
                    # Created hidden; the requested status is applied after the package went through.
                    pro_id = client.add_problem(problem_name(label) or f"p{label}", STATUS_HIDDEN, PROBLEM_TYPES["batch"])
                    # Record the mapping right away: if the package fails the problem still
                    # exists and can be fixed with `update`.
                    mapping[label] = pro_id
                    save_mapping(mapping_file, mapping)
                    print(f"Created TOJ problem #{pro_id}", flush=True)

                client.apply_package(pro_id, package)
            # update keeps the TOJ name in sync with the TPS title (TPS repo is the source of truth);
            # add already created the problem with that name.
            name = problem_name(label) if action == "update" else None
            if name is not None or status is not None:
                client.update_general(pro_id, name=name, status=status)
            rows.append((label, pro_id, "OK"))
        except (TojError, OSError, requests.RequestException) as exc:
            error(f"{label}: {exc}")
            rows.append((label, pro_id, f"FAILED: {str(exc).splitlines()[0]}"))

    write_summary(rows)
    return 1 if any(not row[2].startswith("OK") for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
