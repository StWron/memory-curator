#!/usr/bin/env python3
"""아티팩트 이관 파이프라인.

Claude 메모리 수집은 하지 않음. 지침은 store/memory에 직접 두고 memory-mcp 커넥터로 읽고 씀.
inbox/<run>/memory/가 있으면 collect가 실패함(예전 방식 수집이 store/memory를 덮어쓰지 않게).

층 분리:
  collect  inbox/<run>/ 원본 + sources.json  → manifest.stages.collect
  model    outbox/<run>/ 결과 + changes.json → manifest.stages.model
  apply    outbox 검증 → store/ 반영 + git 커밋 → manifest.stages.apply
  diagnose manifest와 파일을 대조해 어느 층에서 틀어졌는지 판정

보관 저장소(git) 폴더에서 실행하거나 CLAUDE_ARCHIVE 환경변수로 그 폴더를 지정.
  python <스킬>/scripts/pipeline.py new
  python <스킬>/scripts/pipeline.py collect  RUN
  python <스킬>/scripts/pipeline.py model    RUN [--passthrough]
  python <스킬>/scripts/pipeline.py apply    RUN [--no-commit]
  python <스킬>/scripts/pipeline.py diagnose RUN
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("CLAUDE_ARCHIVE") or Path.cwd()).resolve()
SCHEMA = 1
# 메모리는 git(store/), 파일(아티팩트)은 드라이브 동기화 폴더. config.json의 artifact_root로 지정
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig")) if (ROOT / "config.json").exists() else {}
KINDS = {"artifact"}
REQUIRED = {
    "artifact": ["title", "artifact_id", "source", "exported_at"],
}


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def dest_root(kind: str) -> Path:
    if kind == "artifact":
        return Path(CONFIG.get("artifact_root", ROOT / "drive"))
    return ROOT / "store"


def dest_of(rel_path: str) -> Path:
    return dest_root(rel_path.split("/", 1)[0]) / rel_path


def paths(run: str):
    return {
        "inbox": ROOT / "inbox" / run,
        "outbox": ROOT / "outbox" / run,
        "run": ROOT / "runs" / run,
        "manifest": ROOT / "runs" / run / "manifest.json",
        "store": ROOT / "store",
    }


def write_atomic(path: Path, data: bytes):
    """같은 폴더 임시 파일에 쓰고 fsync 후 교체. 중간에 죽어도 이전 파일이 남는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_json(path: Path, data):
    write_atomic(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_json(path: Path):
    """BOM 허용. 실패 시 (None, 사유)."""
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), None
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return None, f"{path.name} 읽기 실패: {type(e).__name__}: {e}"


def load_manifest(run: str) -> dict:
    m = paths(run)["manifest"]
    if m.exists():
        data, err = read_json(m)
        if data is not None:
            return data
        bad = m.with_name(f"manifest.corrupt-{dt.datetime.now().strftime('%H%M%S')}.json")
        os.replace(m, bad)
        print(f"manifest 손상, {bad.name}로 옮기고 새로 시작: {err}", file=sys.stderr)
        return {"schema": SCHEMA, "run_id": run, "created": now(), "stages": {},
                "recovered_from": bad.name}
    return {"schema": SCHEMA, "run_id": run, "created": now(), "stages": {}}


def save_manifest(run: str, data: dict):
    write_json(paths(run)["manifest"], data)


def files_under(base: Path):
    """kind/ 아래 실제 데이터 파일만 (sources.json, changes.json 제외)."""
    out = []
    for kind in sorted(KINDS):
        d = base / kind
        if d.exists():
            out += sorted(p for p in d.rglob("*") if p.is_file())
    return out


def rel(p: Path, base: Path) -> str:
    return p.relative_to(base).as_posix()


# ---------- frontmatter ----------
def parse_frontmatter(text: str):
    """(dict, 오류) — 단순 'key: value' 수준만 본다. YAML 전체 파서는 쓰지 않음."""
    if text.startswith("﻿"):
        return None, "BOM 포함"
    if not text.startswith("---\n"):
        return None, "frontmatter 시작(---) 없음"
    end = text.find("\n---", 4)
    if end < 0:
        return None, "frontmatter 끝(---) 없음"
    fm = {}
    for line in text[4:end].splitlines():
        if not line.strip() or line.startswith((" ", "\t", "-")):
            continue
        if ":" not in line:
            return None, f"frontmatter 줄 형식 오류: {line[:40]}"
        k, v = line.split(":", 1)
        fm[k.strip()] = v.strip().strip('"')
    return fm, None


def validate(path: Path, kind: str):
    try:
        text = path.read_text(encoding="utf-8", newline="\n")
    except UnicodeDecodeError:
        return "UTF-8 아님"
    if "\r\n" in text:
        return "CRLF 줄바꿈"
    fm, err = parse_frontmatter(text)
    if err:
        return err
    missing = [k for k in REQUIRED[kind] if not fm.get(k)]
    if missing:
        return "필수 필드 없음: " + ", ".join(missing)
    return None


# ---------- stages ----------
def cmd_new(_):
    base = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run, i = base, 1
    while (ROOT / "runs" / run).exists():
        i += 1
        run = f"{base}-{i}"
    p = paths(run)
    for k in ("inbox", "outbox", "run"):
        p[k].mkdir(parents=True, exist_ok=True)
    save_manifest(run, load_manifest(run))
    print(run)


def cmd_collect(a):
    """수집기(MCP 쪽)가 inbox에 파일과 sources.json을 넣은 뒤 실행.
    sources.json: {"<kind>/<path>": {"source": "...", "source_version": "...",
                   "expected_bytes": n?, "expected_sha256": "..."?}}"""
    p = paths(a.run)
    man = load_manifest(a.run)
    src_file = p["inbox"] / "sources.json"
    files, errors = [], []
    sources = {}
    if src_file.exists():
        sources, err = read_json(src_file)
        if sources is None:
            man["stages"]["collect"] = {"status": "fail", "at": now(), "count": 0, "files": [],
                                        "errors": [{"path": "sources.json", "reason": err}]}
            save_manifest(a.run, man)
            print("collect fail:", err)
            return 1
    if (p["inbox"] / "memory").exists():
        reason = "Claude 메모리 수집은 중단됨: 지침은 store/memory에 직접 두고 memory-mcp로 관리함. inbox/memory를 지우고 다시 실행"
        man["stages"]["collect"] = {"status": "fail", "at": now(), "count": 0, "files": [],
                                    "errors": [{"path": "memory/", "reason": reason}]}
        save_manifest(a.run, man)
        print("collect fail:", reason)
        return 1
    present = set()
    for f in files_under(p["inbox"]):
        r = rel(f, p["inbox"])
        present.add(r)
        s = sources.get(r, {})
        h, n = sha256(f), f.stat().st_size
        entry = {"path": r, "sha256": h, "bytes": n, **{k: v for k, v in s.items() if not k.startswith("expected_")}}
        if "expected_sha256" in s and s["expected_sha256"] != h:
            errors.append({"path": r, "reason": "원본 해시와 다름"})
        if "expected_bytes" in s and s["expected_bytes"] != n:
            errors.append({"path": r, "reason": f"원본 크기 {s['expected_bytes']}B, 수집본 {n}B"})
        if r not in sources:
            errors.append({"path": r, "reason": "sources.json에 출처 없음"})
        files.append(entry)
    for r in sorted(set(sources) - present):
        errors.append({"path": r, "reason": "출처 목록에 있으나 파일 없음"})
    status = "fail" if not files else ("warn" if errors else "ok")
    man["stages"]["collect"] = {"status": status, "at": now(), "count": len(files), "files": files, "errors": errors}
    save_manifest(a.run, man)
    print(f"collect {status}: {len(files)}개, 오류 {len(errors)}")
    for e in errors:
        print("  -", e["path"], e["reason"])
    return 0 if status != "fail" else 1


def cmd_model(a):
    """모델 층 결과 기록. --passthrough면 inbox를 그대로 outbox로 복사(정제 없음).
    changes.json: [{"path": "...", "action": "keep|modify|drop|add", "note": "..."}]"""
    p = paths(a.run)
    man = load_manifest(a.run)
    if man["stages"].get("collect", {}).get("status") not in ("ok", "warn"):
        print("collect 단계가 통과하지 않음", file=sys.stderr)
        return 1
    ch_file = p["outbox"] / "changes.json"
    if a.passthrough:
        if p["outbox"].exists():
            shutil.rmtree(p["outbox"])
        changes = []
        for f in files_under(p["inbox"]):
            r = rel(f, p["inbox"])
            dst = p["outbox"] / r
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dst)
            changes.append({"path": r, "action": "keep"})
        write_json(ch_file, changes)
    if not ch_file.exists():
        err = "outbox/changes.json 없음"
        changes = None
    else:
        changes, err = read_json(ch_file)
    if changes is None:
        man["stages"]["model"] = {"status": "fail", "at": now(), "passthrough": bool(a.passthrough),
                                  "count": 0, "files": [], "errors": [{"path": "changes.json", "reason": err}]}
        save_manifest(a.run, man)
        print("model fail:", err)
        return 1
    inbox_hash = {e["path"]: e["sha256"] for e in man["stages"]["collect"]["files"]}
    listed = {c["path"] for c in changes}
    files, errors = [], []
    for c in changes:
        r, act = c["path"], c["action"]
        f = p["outbox"] / r
        e = {"path": r, "action": act, "from_sha256": inbox_hash.get(r)}
        if c.get("note"):
            e["note"] = c["note"]
        if act == "drop":
            if f.exists():
                errors.append({"path": r, "reason": "drop인데 outbox에 파일 있음"})
        else:
            if not f.exists():
                errors.append({"path": r, "reason": f"{act}인데 outbox에 파일 없음"})
                continue
            e["sha256"] = sha256(f)
            if act == "keep" and e["sha256"] != e["from_sha256"]:
                errors.append({"path": r, "reason": "keep인데 inbox와 내용 다름"})
            if act == "modify" and e["sha256"] == e["from_sha256"]:
                errors.append({"path": r, "reason": "modify인데 변경 없음"})
        files.append(e)
    for f in files_under(p["outbox"]):
        if rel(f, p["outbox"]) not in listed:
            errors.append({"path": rel(f, p["outbox"]), "reason": "changes.json에 없는 파일"})
    status = "warn" if errors else "ok"
    man["stages"]["model"] = {"status": status, "at": now(), "passthrough": bool(a.passthrough),
                              "count": len(files), "files": files, "errors": errors}
    save_manifest(a.run, man)
    print(f"model {status}: {len(files)}개, 오류 {len(errors)}")
    for e in errors:
        print("  -", e["path"], e["reason"])
    return 0


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8")


def cmd_apply(a):
    """검증 통과분만 store/에 반영. 모델 판단·수정 없음."""
    p = paths(a.run)
    man = load_manifest(a.run)
    model = man["stages"].get("model")
    if not model or model["status"] == "fail":
        print("model 단계가 통과하지 않음", file=sys.stderr)
        return 1
    use_git = not a.no_commit and (ROOT / ".git").exists()
    if use_git:
        dirty = git("status", "--porcelain", "--", "store/memory").stdout.strip()
        if dirty:
            print("store에 커밋 안 된 변경이 있어 중단 (이전 apply 중단 흔적일 수 있음). "
                  "확인 후 'git checkout -- store' 또는 커밋하고 다시 실행:\n" + dirty, file=sys.stderr)
            return 1
    col_bad = {e["path"] for e in man["stages"]["collect"]["errors"]}
    bad_paths = {e["path"] for e in model["errors"]}
    applied, rejected, unchanged = [], [], []
    for e in model["files"]:
        r, act = e["path"], e["action"]
        kind = r.split("/", 1)[0]
        dst = dest_of(r)
        if r in col_bad:
            rejected.append({"path": r, "reason": "collect 단계 오류"}); continue
        if r in bad_paths:
            rejected.append({"path": r, "reason": "model 단계 오류"}); continue
        if kind not in KINDS:
            rejected.append({"path": r, "reason": f"알 수 없는 종류 {kind}"}); continue
        if kind == "artifact" and not dest_root(kind).exists():
            rejected.append({"path": r, "reason": f"{kind} 저장 위치 없음: {dest_root(kind)}"}); continue
        if act == "drop":
            if dst.exists():
                dst.unlink(); applied.append({"path": r, "action": "drop"})
            continue
        src = p["outbox"] / r
        if not src.exists():
            rejected.append({"path": r, "reason": "outbox 파일 없음"}); continue
        if sha256(src) != e["sha256"]:
            rejected.append({"path": r, "reason": "model 기록 이후 outbox 파일이 바뀜"}); continue
        if kind in REQUIRED and src.suffix == ".md":
            err = validate(src, kind)
            if err:
                rejected.append({"path": r, "reason": err}); continue
        if dst.exists() and sha256(dst) == e["sha256"]:
            unchanged.append(r); continue
        write_atomic(dst, src.read_bytes())
        if sha256(dst) != e["sha256"]:
            rejected.append({"path": r, "reason": "store 복사 후 해시 불일치"}); dst.unlink(); continue
        applied.append({"path": r, "action": act, "sha256": e["sha256"]})
    status = "fail" if rejected and not applied and not unchanged else ("warn" if rejected else "ok")
    stage = {"status": status, "at": now(), "applied": applied, "unchanged": unchanged, "rejected": rejected}
    man["stages"]["apply"] = stage
    save_manifest(a.run, man)
    if rejected:
        write_json(p["run"] / "rejected.json", rejected)
    commit = None
    if use_git:
        git("add", "-A", "--", f"runs/{a.run}",
            *[f"store/{x['path']}" for x in applied if x["path"].startswith("memory/")])
        if git("diff", "--cached", "--quiet").returncode != 0:
            msg = f"run {a.run}: 반영 {len(applied)}, 동일 {len(unchanged)}, 거부 {len(rejected)}"
            res = git("commit", "-m", msg)
            if res.returncode == 0:
                commit = git("rev-parse", "HEAD").stdout.strip()
            else:
                print("git commit 실패:", res.stderr.strip(), file=sys.stderr)
    print(f"apply {status}: 반영 {len(applied)}, 동일 {len(unchanged)}, 거부 {len(rejected)}" + (f", commit {commit[:8]}" if commit else ""))
    for e in rejected:
        print("  -", e["path"], e["reason"])
    return 0 if status != "fail" else 1


def cmd_diagnose(a):
    """handoff의 원인 판정 규칙을 그대로 적용."""
    p = paths(a.run)
    man = load_manifest(a.run)
    st = man["stages"]
    findings = []
    if man.get("recovered_from"):
        findings.append(("기록", f"manifest 손상 이력: {man['recovered_from']} — 해당 단계부터 다시 실행"))
    col = st.get("collect")
    has_inbox = bool(files_under(p["inbox"]))
    if not col:
        findings.append(("MCP" if not has_inbox else "기록",
                         "inbox가 비었음 (인증 만료·내보내기 실패 의심)" if not has_inbox
                         else "inbox는 있으나 collect 기록 없음 — collect 실행"))
    elif col["status"] == "fail" and col["count"] == 0 and col["errors"] and col["errors"][0]["path"] == "sources.json":
        findings.append(("MCP", col["errors"][0]["reason"]))
    elif col["count"] == 0:
        findings.append(("MCP", "inbox가 비었음 (인증 만료·내보내기 실패 의심)"))
    else:
        for e in col["files"]:
            f = p["inbox"] / e["path"]
            if not f.exists() or sha256(f) != e["sha256"]:
                findings.append(("MCP", f"{e['path']}: inbox 파일이 수집 기록과 다름"))
        for e in col["errors"]:
            findings.append(("MCP", f"{e['path']}: {e['reason']}"))
    mod = st.get("model")
    if col and mod:
        for e in mod["errors"]:
            findings.append(("모델", f"{e['path']}: {e['reason']}"))
    ap = st.get("apply")
    if mod and ap:
        for e in ap["rejected"]:
            findings.append(("반영", f"{e['path']}: {e['reason']}"))
        for e in mod["files"]:
            if e["action"] == "drop" or e["path"] in {x["path"] for x in ap["rejected"]}:
                continue
            f = dest_of(e["path"])
            if not f.exists():
                findings.append(("반영·동기화", f"{e['path']}: store에 없음"))
            elif sha256(f) != e["sha256"]:
                findings.append(("반영·동기화", f"{e['path']}: store 내용이 outbox와 다름"))
    stages = " / ".join(f"{k}={v['status']}" for k, v in st.items())
    print(f"run {a.run}: {stages or '기록 없음'}")
    if not findings:
        print("이상 없음")
    for layer, msg in findings:
        print(f"  [{layer}] {msg}")
    return 1 if findings else 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("new").set_defaults(fn=cmd_new)
    for name, fn in (("collect", cmd_collect), ("diagnose", cmd_diagnose)):
        s = sub.add_parser(name); s.add_argument("run"); s.set_defaults(fn=fn)
    s = sub.add_parser("model"); s.add_argument("run"); s.add_argument("--passthrough", action="store_true"); s.set_defaults(fn=cmd_model)
    s = sub.add_parser("apply"); s.add_argument("run"); s.add_argument("--no-commit", action="store_true"); s.set_defaults(fn=cmd_apply)
    a = ap.parse_args()
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
