#!/usr/bin/env bash
# Checks everything git is about to commit for real secrets. Run from the repo root after `git add`.
# It compares staged files against the actual values in your local secret files (.env.*,
# agents.*.json, seal.*.pem) and prints only file and variable names, never the values.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

python3 - <<'PY'
import glob, json, os, re, subprocess, sys

secrets = {}  # value (lowercase, no 0x) -> where it came from

def add(value, label):
    v = str(value).strip().strip('"').strip("'")
    v = v[2:] if v.lower().startswith("0x") else v
    if len(v) >= 16 and not re.fullmatch(r"[0-9a-fA-F]{40}", v):  # skip plain addresses (public)
        secrets[v.lower()] = label

for f in glob.glob(".env*"):
    if f.endswith(".example"):
        continue
    for line in open(f, errors="ignore"):
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            if re.search(r"KEY|SECRET|TOKEN|MNEMONIC|PASSWORD", k) and "PUBLIC" not in k:
                add(v.split("#")[0], f"{f}:{k.strip()}")
                for h in re.findall(r"[0-9a-fA-F]{64}", v):  # keys inside JSON values (HL_AGENT_KEYS...)
                    add(h, f"{f}:{k.strip()}")

def walk(x, label):
    if isinstance(x, dict):
        for k, v in x.items():
            walk(v, f"{label}.{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            walk(v, f"{label}[{i}]")
    elif isinstance(x, str) and re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", x.strip()):
        add(x, label)

for f in glob.glob("agents*.json"):
    try:
        walk(json.load(open(f)), f)
    except Exception:
        pass

for f in glob.glob("seal.*.pem"):
    body = "".join(l.strip() for l in open(f) if "-----" not in l)
    for i in range(0, max(len(body) - 64, 1), 64):
        add(body[i:i + 64], f)

staged = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
                        capture_output=True, text=True, check=True).stdout.split()
bad_names = re.compile(r"(^|/)(\.env(?!\.example$)[^/]*|agents[^/]*\.json|[^/]*\.pem|[^/]*\.key|[^/]*\.db)$")
real_pem = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----\s*[A-Za-z0-9+/=]{40}")

problems = []
for path in staged:
    if bad_names.search(path):
        problems.append(f"{path}: this kind of file must never be committed")
        continue
    try:
        text = open(path, errors="ignore").read()
    except (IsADirectoryError, FileNotFoundError):
        continue
    low = text.lower()
    for value, label in secrets.items():
        if value in low:
            problems.append(f"{path}: contains the value of {label}")
    if real_pem.search(text):
        problems.append(f"{path}: contains a private key block")

print(f"checked {len(staged)} staged files against {len(secrets)} local secret values")
if problems:
    print("\nSTOP, do not push:")
    for p in problems:
        print("  " + p)
    sys.exit(1)
print("clean: no secrets found")
PY
