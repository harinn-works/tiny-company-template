#!/usr/bin/env python3
"""TinyCompany Codex見張りランナー。

部長（ChatGPT等）が仕事Issueへ書いた tc-request メタデータ付き依頼コメントを
ポーリングで検知し、着手宣言を投稿してから PC 上の Codex CLI を起動／再開し、
結果を報告コメントとして同じIssueへ投稿する。

- 承認の自動代行はしない。依頼に承認参照（人間が承認した計画の記録への参照）が
  無い場合は実行せず human_wait 報告を残す。
- 同じ依頼IDは二度処理しない（state ファイルに記録）。同一席の並行起動もしない
  （ロックファイル）。
- Codex の session ID は初回実行の JSONL `thread.started` から取得して保存し、
  次回は明示IDで `codex exec resume` する（--last は使わない）。
- 認識確認フェーズ（phase=recognition）は読み取り専用サンドボックスで実行する。

設定は config.json（config.example.json 参照）。トークンは設定ファイルに書かず、
token_file（鍵ファイル）か環境変数 TC_GITHUB_TOKEN から読む。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

META = re.compile(
    r"<!--\s*tc-request\s+kind=(\w+)(?:\s+fromSeat=(\d+))?(?:\s+toSeat=(\d+))?"
    r"(?:\s+rootRequestId=(\d+))?(?:\s+inReplyTo=(\d+))?(?:\s+phase=(\w+))?\s*-->"
)


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("repo", "issue", "seat", "workdir"):
        if key not in cfg:
            raise SystemExit(f"config missing: {key}")
    cfg.setdefault("api_base", "https://api.github.com")
    cfg.setdefault("poll_seconds", 30)
    cfg.setdefault("state_file", os.path.join(os.path.dirname(os.path.abspath(path)), "state.json"))
    cfg.setdefault("codex_command", ["codex"])
    cfg.setdefault("require_approval_ref", True)
    return cfg


def load_token(cfg):
    tok = os.environ.get("TC_GITHUB_TOKEN")
    if tok:
        return tok.strip()
    tf = cfg.get("token_file")
    if tf and os.path.exists(os.path.expanduser(tf)):
        with open(os.path.expanduser(tf), encoding="utf-8") as f:
            return f.read().strip()
    return None


class GitHub:
    def __init__(self, cfg):
        self.base = cfg["api_base"].rstrip("/")
        self.repo = cfg["repo"]
        self.token = load_token(cfg)

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "tinycompany-codex-runner/1.0")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if data:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode() or "{}")

    def list_comments(self, issue):
        out, page = [], 1
        while True:
            batch = self._req("GET", f"/repos/{self.repo}/issues/{issue}/comments?per_page=100&page={page}")
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def comment(self, issue, body):
        return self._req("POST", f"/repos/{self.repo}/issues/{issue}/comments", {"body": body})


def load_state(cfg):
    if os.path.exists(cfg["state_file"]):
        with open(cfg["state_file"], encoding="utf-8") as f:
            return json.load(f)
    return {"processed": [], "session_id": None}


def save_state(cfg, state):
    tmp = cfg["state_file"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, cfg["state_file"])


def find_requests(comments, seat, processed):
    reqs = []
    for c in comments:
        m = META.search(c.get("body") or "")
        if not m:
            continue
        kind, from_seat, to_seat, root, _in_reply, phase = m.groups()
        if kind not in ("request", "revision_request"):
            continue
        if to_seat is None or int(to_seat) != int(seat):
            continue
        if c["id"] in processed:
            continue
        reqs.append({
            "id": c["id"], "kind": kind, "from_seat": from_seat,
            "root": root or str(c["id"]), "phase": phase or "recognition",
            "body": c["body"],
        })
    return reqs


def has_approval_ref(body):
    return "承認参照" in body or "approvalRef" in body


def build_prompt(cfg, req):
    phase_note = (
        "これは認識確認フェーズです。ファイルは編集せず、変更対象・実装手順・"
        "受入テスト・質問・承認済み計画からの逸脱の有無だけを報告してください。"
        if req["phase"] == "recognition" else
        "これは実装フェーズです。承認済み計画とマイルストーンの範囲内だけ作業し、"
        "マイルストーン到達で止まって、差分・テスト結果・verified/unmet/next を報告してください。"
        "範囲拡大・本番・マージ・権限変更が必要になったら作業せず、その旨を報告してください。"
    )
    return (
        f"TinyCompany の仕事Issue（{cfg['repo']} #{cfg['issue']}）で、部長から席 #{cfg['seat']} 宛ての依頼です。\n"
        f"依頼ID: {req['id']}\n{phase_note}\n\n--- 依頼本文 ---\n{req['body']}\n"
    )


def run_codex(cfg, state, req):
    prompt = build_prompt(cfg, req)
    cmd = list(cfg["codex_command"])
    if state.get("session_id"):
        cmd += ["exec", "resume", state["session_id"]]
    else:
        cmd += ["exec", "--json", "-C", cfg["workdir"]]
        if req["phase"] == "recognition":
            cmd += ["--sandbox", "read-only"]
    cmd += [prompt]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=cfg.get("timeout_seconds", 3600))
    session_id, final = state.get("session_id"), ""
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            if line:
                final = line
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            session_id = ev["thread_id"]
        item = ev.get("item") or {}
        if item.get("type") == "agent_message" and item.get("text"):
            final = item["text"]
    if not final:
        final = (proc.stdout or proc.stderr or "").strip()[-4000:]
    return proc.returncode, session_id, final


def process_once(cfg, gh, dry_run=False):
    state = load_state(cfg)
    comments = gh.list_comments(cfg["issue"])
    reqs = find_requests(comments, cfg["seat"], set(state["processed"]))
    handled = 0
    for req in reqs:
        handled += 1
        if cfg["require_approval_ref"] and not has_approval_ref(req["body"]):
            body = (
                f"【Codex見張りランナー】依頼ID {req['id']} を受信しましたが、承認参照"
                "（人間が承認した計画の記録への参照）が無いため実行しません。"
                "部長は承認記録を添えて再依頼してください。\n\n"
                f"<!-- tc-request kind=human_wait fromSeat={cfg['seat']} rootRequestId={req['root']} inReplyTo={req['id']} -->\n"
                f"<!-- tc-status status=未着手 seat={cfg['seat']} -->"
            )
            if not dry_run:
                gh.comment(cfg["issue"], body)
            state["processed"].append(req["id"])
            save_state(cfg, state)
            continue
        ack = (
            f"【Codex】着手宣言：依頼ID {req['id']}（{req['phase']}）を受信しました。作業を開始します。\n\n"
            f"<!-- tc-status status=作業中 seat={cfg['seat']} -->"
        )
        if dry_run:
            print(f"[dry-run] would ack + run codex for request {req['id']}")
            continue
        gh.comment(cfg["issue"], ack)
        try:
            rc, session_id, final = run_codex(cfg, state, req)
        except Exception as e:  # 起動失敗は human_wait として残し、自動再試行しない
            body = (
                f"【Codex見張りランナー】依頼ID {req['id']} のCodex起動に失敗しました：{e}\n"
                "自動再試行はしません。部長／人間が状態を確認してください。\n\n"
                f"<!-- tc-request kind=human_wait fromSeat={cfg['seat']} rootRequestId={req['root']} inReplyTo={req['id']} -->\n"
                f"<!-- tc-status status=未着手 seat={cfg['seat']} -->"
            )
            gh.comment(cfg["issue"], body)
            state["processed"].append(req["id"])
            save_state(cfg, state)
            continue
        if session_id:
            state["session_id"] = session_id
        report = (
            f"【Codex】報告：依頼ID {req['id']}（{req['phase']}、終了コード {rc}）\n\n{final}\n\n"
            f"<!-- tc-request kind=report fromSeat={cfg['seat']} rootRequestId={req['root']} inReplyTo={req['id']} -->\n"
            f"<!-- tc-status status=未着手 seat={cfg['seat']} -->"
        )
        gh.comment(cfg["issue"], report)
        state["processed"].append(req["id"])
        save_state(cfg, state)
    return handled


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--once", action="store_true", help="1回だけ確認して終了")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = load_config(args.config)
    lock_path = cfg["state_file"] + ".lock"
    if os.path.exists(lock_path):
        print("already running (lock exists); exit", file=sys.stderr)
        return 0
    with open(lock_path, "w") as f:
        f.write(str(os.getpid()))
    try:
        gh = GitHub(cfg)
        while True:
            n = process_once(cfg, gh, dry_run=args.dry_run)
            if args.once:
                print(f"handled {n} request(s)")
                return 0
            time.sleep(cfg["poll_seconds"])
    finally:
        if os.path.exists(lock_path):
            os.remove(lock_path)


if __name__ == "__main__":
    sys.exit(main())
