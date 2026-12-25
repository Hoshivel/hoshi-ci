#!/usr/bin/env python3
"""檢查本倉庫的 workflow 守住了公開倉庫該守的東西。

本倉庫是公開的，而其中幾支拿得到讀私有倉庫的 HOSHIVEL_CI_TOKEN。README 對外的
每一句承諾都在這裡有一條對應的檢查——沒有被檢查的承諾，在它被打破的那天不會有
任何症狀：

1. YAML 禁止重複鍵與 `"on"`／`on` 混用；檔案掃描不區分副檔名大小寫。
2. 每個 `uses:` 都釘 40 字元 commit SHA（本倉庫的 `./` 除外）。
3. 引用的 secret 只有 GITHUB_TOKEN 與 HOSHIVEL_CI_TOKEN（不分大小寫）；禁止整批、
   動態或裸 context 取用，也禁止透過 `secrets: inherit` 或 reusable workflow 傳遞。
4. 任何 workflow 都不掛外人觸發得了、又拿得到 secret 的事件
   （`pull_request_target`、`workflow_run`、`issue_comment`…）。
5. 只有已登記的四支 workflow（`dispatch.yml`、`windows.yml`、`cdp-windows.yml`、
   `guides-windows.yml`）可引用 `HOSHIVEL_CI_TOKEN`，且不得放在 workflow／job `env`、
   `container`、`services` 或 `defaults`。
6. 四支已登記 workflow 各自驗證權限、觸發事件、準入輸出傳遞、固定 checkout、
   步驟鍵白名單、`id` 唯一性、精確 `env` 與精確命令腳本；執行被驗證程式碼的
   步驟一律不得持有 token。
7. 拿得到 token 的 workflow 不用快取、不上傳 artifact，`setup-go` 明寫 `cache: false`、
   `setup-node` 明寫 `package-manager-cache: false` 且無 `cache`、`setup-python` 無 `cache`，
   也不以 `actions/checkout` 取別的倉庫。

**認不出來一律算不合規**：認不出來就檢查不到，而檢查不到的輸出與「檢查過，沒問題」
長得一模一樣。

用法：
  check-workflows.py            檢查 .github/workflows/
  check-workflows.py selftest   只跑內建案例
"""

from __future__ import annotations

import copy
import re
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "HOSHIVEL_CI_TOKEN"
TOKEN_LOWER = TOKEN.lower()
TOKEN_EXPR = "${{ secrets.HOSHIVEL_CI_TOKEN }}"
CHECKOUT_ACTION = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_GO_ACTION = "actions/setup-go@d8cbb8045d7f43706b9177cceb36c1f91a6644d5"
SETUP_NODE_ACTION = "actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1"
SETUP_PYTHON_ACTION = "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
PYYAML_REQ_REL = Path("tools/requirements-pyyaml.txt")
# Reject the PyYAML 6.0.3 source tarball so setup.py can never be allowed by hash.
PYYAML_SDIST_SHA256 = "d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f"
WORKER_PYYAML_RUN = (
    "python -m pip install --disable-pip-version-check --quiet "
    "--require-hashes --only-binary=:all: -r ci/tools/requirements-pyyaml.txt"
)
CI_PYYAML_RUN = (
    "python -m pip install --disable-pip-version-check --quiet "
    "--require-hashes --only-binary=:all: -r tools/requirements-pyyaml.txt"
)
ALLOWED_SECRETS = {"github_token", TOKEN_LOWER}
# Events whose runs get secrets while their inputs are chosen by whoever opened
# an issue, a comment or a fork.
FORBIDDEN_EVENTS = {
    "pull_request_target", "workflow_run", "issue_comment", "issues",
    "pull_request_review", "pull_request_review_comment", "discussion", "discussion_comment",
}
TOKEN_EVENTS = {"schedule", "workflow_dispatch"}
TOKEN_WORKFLOWS = {"dispatch.yml", "windows.yml", "cdp-windows.yml", "guides-windows.yml"}
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
SECRETS_WORD = re.compile(r"\bsecrets\b", re.IGNORECASE | re.ASCII)
SECRET_PROP = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_-]*)(?![A-Za-z0-9_-])", re.IGNORECASE | re.ASCII)
PIP_INSTALL = re.compile(
    r"(?:"
    r"\bpip(?:\d+(?:\.\d+)*)?(?:\.exe)?\b"
    r"|\bpython(?:\d+(?:\.\d+)*)?(?:\.exe)?\s+-m\s+['\"]?pip(?:\.__main__)?['\"]?\b"
    r"|\bimport\s+pip\b"
    r"|\bpip\._internal\b"
    r"|\bensurepip\b"
    r")",
    re.IGNORECASE | re.ASCII,
)
HASH_TOKEN = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")
UNICODE_LINE_SEPS = ("\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
INPUT_ENV = {
    "REPO": "${{ inputs.repo }}",
    "SHA": "${{ inputs.sha }}",
    "BASE": "${{ inputs.base }}",
    "MERGE": "${{ inputs.merge }}",
    "PR": "${{ inputs.pr }}",
}
ADMIT_ENV = {"SOURCE_TOKEN": TOKEN_EXPR, **INPUT_ENV}
FETCH_ENV = {
    "TOKEN": TOKEN_EXPR,
    "OWNER": "${{ github.repository_owner }}",
    "REPO": "${{ inputs.repo }}",
    "SHA": "${{ inputs.merge }}",
}
STANDARD_FETCH_RUN = """\
set -euo pipefail
trap '[ -z "${RUNNER_TEMP:-}" ] || rm -f "${RUNNER_TEMP}/source-fetch.log" "${RUNNER_TEMP}/source-checkout.log" || true' EXIT
if [ -z "${TOKEN}" ]; then
  echo "::error::缺少 HOSHIVEL_CI_TOKEN。本倉庫須可讀此 organization secret；來源準入需要 Contents: read 與 Pull requests: read。"
  exit 1
fi
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0="url.https://x-access-token:${TOKEN}@github.com/.insteadOf"
export GIT_CONFIG_VALUE_0="https://github.com/"
git init -q src
git -C src remote add origin "https://github.com/${OWNER}/${REPO}"
if ! git -C src fetch -q --depth=1 --no-tags origin "${SHA}" > "${RUNNER_TEMP}/source-fetch.log" 2>&1; then
  echo "::error::Source fetch failed; private output withheld"
  exit 1
fi
if ! git -C src -c advice.detachedHead=false checkout -q FETCH_HEAD > "${RUNNER_TEMP}/source-checkout.log" 2>&1; then
  echo "::error::Source checkout failed; private output withheld"
  exit 1
fi
test "$(git -C src rev-parse HEAD)" = "${SHA}"
""".rstrip("\n")
GUIDES_FETCH_RUN = """\
set -euo pipefail
trap '[ -z "${RUNNER_TEMP:-}" ] || rm -f "${RUNNER_TEMP}/source-fetch.log" "${RUNNER_TEMP}/source-checkout.log" || true' EXIT
if [ -z "${TOKEN}" ]; then
  echo "::error::缺少 HOSHIVEL_CI_TOKEN。本倉庫須可讀此 organization secret；來源準入需要 Contents: read 與 Pull requests: read。"
  exit 1
fi
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0="url.https://x-access-token:${TOKEN}@github.com/.insteadOf"
export GIT_CONFIG_VALUE_0="https://github.com/"
git init -q src
git -C src remote add origin "https://github.com/${OWNER}/${REPO}"
git -C src config core.longpaths true
git -C src config core.sparseCheckout true
git -C src config core.sparseCheckoutCone false
git -C src config remote.origin.promisor true
git -C src config remote.origin.partialclonefilter blob:none
printf '/.github/workflows/windows-guides.yml\\n/tools/check-agent-rules.py\\n/tools/_console.py\\n' > src/.git/info/sparse-checkout
if ! git -C src fetch -q --filter=blob:none --depth=1 --no-tags origin "${SHA}" > "${RUNNER_TEMP}/source-fetch.log" 2>&1; then
  echo "::error::Source fetch failed; private output withheld"
  exit 1
fi
if ! git -C src -c advice.detachedHead=false checkout -q FETCH_HEAD > "${RUNNER_TEMP}/source-checkout.log" 2>&1; then
  echo "::error::Source checkout failed; private output withheld"
  exit 1
fi
test "$(git -C src rev-parse HEAD)" = "${SHA}"
test -f src/.github/workflows/windows-guides.yml
test -f src/tools/check-agent-rules.py
test -f src/tools/_console.py
""".rstrip("\n")
MOD_DOWNLOAD_RUN = """\
set -euo pipefail
trap '[ -z "${RUNNER_TEMP:-}" ] || rm -f "${RUNNER_TEMP}/mod-download.log" || true' EXIT
if [ -z "${TOKEN}" ]; then
  echo "::error::缺少 HOSHIVEL_CI_TOKEN。本倉庫須可讀此 organization secret；來源準入需要 Contents: read 與 Pull requests: read。"
  exit 1
fi
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0="url.https://x-access-token:${TOKEN}@github.com/.insteadOf"
export GIT_CONFIG_VALUE_0="https://github.com/"
cd "${MODULE_DIR}"
if ! go mod download > "${RUNNER_TEMP}/mod-download.log" 2>&1; then
  echo "::error::Module download failed; private output withheld"
  exit 1
fi
""".rstrip("\n")


class _StrictSafeLoader(yaml.SafeLoader):
    """Reject duplicate mapping keys so shadowed keys cannot bypass checks."""


def _construct_mapping_no_dupes(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False):
    mapping = {}
    seen_typed: set[tuple[type, object]] = set()
    seen_lower: set[str] = set()
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        typed_key = (type(key), key)
        if key in mapping or typed_key in seen_typed:
            raise ValueError(f"重複的 YAML 鍵：{key!r}")
        if isinstance(key, str):
            folded = key.lower()
            if folded in seen_lower:
                raise ValueError(f"大小寫重複的 YAML 鍵：{key!r}")
            seen_lower.add(folded)
        seen_typed.add(typed_key)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_dupes,
)


def load_yaml(text: str) -> object:
    return yaml.load(text, Loader=_StrictSafeLoader)


def _exact_eq(a: object, b: object) -> bool:
    """Compare YAML values recursively with strict Python types (0 != False)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if len(a) != len(b):
            return False
        a_items = {(type(k), k): v for k, v in a.items()}
        b_items = {(type(k), k): v for k, v in b.items()}
        if set(a_items.keys()) != set(b_items.keys()):
            return False
        return all(_exact_eq(a_items[k], b_items[k]) for k in a_items)
    if isinstance(a, list):
        return len(a) == len(b) and all(_exact_eq(x, y) for x, y in zip(a, b))
    return a == b


def _extract_dollar_expressions(text: str) -> tuple[list[str], str, bool]:
    """Extract ${{ ... }} spans while respecting single-quoted strings and '' escapes."""
    exprs: list[str] = []
    residual: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        start = text.find("${{", i)
        if start == -1:
            residual.append(text[i:])
            break
        residual.append(text[i:start])
        j = start + 3
        in_string = False
        closed = False
        while j < n:
            ch = text[j]
            if in_string:
                if ch == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    in_string = False
                j += 1
                continue
            if ch == "'":
                in_string = True
                j += 1
                continue
            if ch == "}" and j + 1 < n and text[j + 1] == "}":
                exprs.append(text[start + 3:j])
                residual.append("true")
                i = j + 2
                closed = True
                break
            j += 1
        if not closed:
            return exprs, "", False
    return exprs, "".join(residual), True


def _strip_expr_strings(expr: str) -> tuple[str, bool]:
    """Blank out single-quoted GitHub Actions string literals ('' escapes quotes)."""
    out: list[str] = []
    i = 0
    n = len(expr)
    in_string = False
    while i < n:
        ch = expr[i]
        if in_string:
            if ch == "'":
                if i + 1 < n and expr[i + 1] == "'":
                    i += 2
                    continue
                in_string = False
                out.append(" ")
            i += 1
            continue
        if ch == "'":
            in_string = True
            out.append(" ")
            i += 1
            continue
        out.append(ch)
        i += 1
    if in_string:
        return "", False
    return "".join(out), True


def _scan_expr_secrets(expr: str) -> tuple[set[str], bool, bool]:
    """Return (secret_names, bare_or_dynamic, valid) for a GitHub Actions expression."""
    stripped, ok = _strip_expr_strings(expr)
    if not ok:
        return set(), False, False
    names: set[str] = set()
    bare_or_dynamic = False
    for match in SECRETS_WORD.finditer(stripped):
        prop = SECRET_PROP.match(stripped, match.start())
        if prop is not None:
            names.add(prop.group(1))
        else:
            bare_or_dynamic = True
    return names, bare_or_dynamic, True


def _collect_secret_info(node: object) -> tuple[set[str], bool, bool]:
    """Scan all ${{ ... }} expressions and implicit if: expressions in a YAML node."""
    names: set[str] = set()
    bare_or_dynamic = False
    valid = True

    def scan_expr(expr: str) -> None:
        nonlocal bare_or_dynamic, valid
        expr_names, expr_bare, expr_ok = _scan_expr_secrets(expr)
        names.update(expr_names)
        if expr_bare:
            bare_or_dynamic = True
        if not expr_ok:
            valid = False

    def walk(cur: object) -> None:
        nonlocal valid
        if isinstance(cur, str):
            exprs, _, ok = _extract_dollar_expressions(cur)
            if not ok:
                valid = False
            for expr in exprs:
                scan_expr(expr)
        elif isinstance(cur, dict):
            for key, value in cur.items():
                walk(key)
                walk(value)
                if isinstance(key, str) and key.lower() == "if":
                    if isinstance(value, bool):
                        continue
                    if not isinstance(value, str):
                        valid = False
                        continue
                    # Also scan the raw if: string so quoted '${{' cannot flip quote parity.
                    scan_expr(value)
                    _, residual, ok = _extract_dollar_expressions(value)
                    if not ok:
                        valid = False
                        continue
                    scan_expr(residual)
        elif isinstance(cur, list):
            for item in cur:
                walk(item)

    walk(node)
    return names, bare_or_dynamic, valid


def strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from strings(key)
            yield from strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from strings(item)


def lower_keys(node):
    if isinstance(node, dict):
        return {str(k).lower(): v for k, v in node.items()}
    return {}


def norm_run(step: dict) -> str:
    value = step.get("run")
    return value.rstrip("\n") if isinstance(value, str) else ""


def has_token_ref(node: object) -> bool:
    names, bare_or_dynamic, valid = _collect_secret_info(node)
    if not valid or bare_or_dynamic:
        return True
    return any(s.lower() == TOKEN_LOWER for s in names)


def events(doc: dict) -> set[str]:
    if "on" in doc and True in doc:
        raise ValueError("同時出現 'on' 與 YAML 1.1 裸 on 鍵")
    lk = lower_keys(doc)
    on = lk.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` as true
    if isinstance(on, str):
        return {on.lower()}
    if isinstance(on, list) and all(isinstance(item, str) for item in on):
        return {item.lower() for item in on}
    if isinstance(on, dict) and all(isinstance(k, str) for k in on):
        return {k.lower() for k in on}
    raise ValueError("認不出 on:")


def _check_step_ids(name: str, steps: list, allowed_ids: dict[int, str], problems: list[str]) -> None:
    seen: set[str] = set()
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            problems.append(f"{name}：步驟 {idx} 不是 mapping")
            continue
        sk = lower_keys(step)
        step_id = sk.get("id")
        if idx in allowed_ids:
            if step_id != allowed_ids[idx]:
                problems.append(f"{name}：步驟 {idx} 的 id 必須為 {allowed_ids[idx]}")
        elif step_id is not None:
            problems.append(f"{name}：步驟 {idx} 不得宣告未預期的 id")
        if isinstance(step_id, str):
            if step_id in seen:
                problems.append(f"{name}：重複的步驟 id：{step_id}")
            seen.add(step_id)


def _check_keys(name: str, mapping: dict, allowed: set[str], label: str, problems: list[str]) -> None:
    extra = set(mapping.keys()) - allowed
    if extra:
        problems.append(f"{name}：{label} 含未允許的鍵：{', '.join(sorted(str(k) for k in extra))}")


def _check_checkout_step(name: str, step: object, expected_with: dict, problems: list[str]) -> None:
    if not isinstance(step, dict):
        problems.append(f"{name}：checkout 步驟無效")
        return
    _check_keys(name, step, {"uses", "with", "name"}, "checkout 步驟", problems)
    if step.get("uses") != CHECKOUT_ACTION or not _exact_eq(step.get("with"), expected_with):
        problems.append(f"{name}：checkout 步驟必須使用固定 SHA 與允許的 with 設定")


def _check_exact_step(
    name: str,
    step: object,
    *,
    allowed_keys: set[str],
    expected_run: str | None = None,
    expected_env: dict | None = None,
    expected_if: str | None = None,
    expected_id: str | None = None,
    problems: list[str],
    label: str,
) -> None:
    if not isinstance(step, dict):
        problems.append(f"{name}：{label} 不是 mapping")
        return
    _check_keys(name, step, allowed_keys, label, problems)
    if expected_run is not None and norm_run(step) != expected_run:
        problems.append(f"{name}：{label} 的 run 內容不符合固定規格")
    if expected_env is not None and not _exact_eq(step.get("env"), expected_env):
        problems.append(f"{name}：{label} 的 env 不符合固定白名單")
    if expected_if is not None and not _exact_eq(step.get("if"), expected_if):
        problems.append(f"{name}：{label} 缺少或篡改 if 守門")
    if expected_id is not None and not _exact_eq(step.get("id"), expected_id):
        problems.append(f"{name}：{label} 的 id 必須為 {expected_id}")


def check_doc(name: str, doc: object) -> list[str]:
    if not isinstance(doc, dict):
        return [f"{name}：不是 mapping"]
    problems: list[str] = []
    lk = lower_keys(doc)

    try:
        triggers = events(doc)
    except ValueError as err:
        return [f"{name}：{err}"]
    for event in sorted(triggers & FORBIDDEN_EVENTS):
        problems.append(f"{name}：掛了 {event}")

    secret_names, bare_or_dynamic, expr_valid = _collect_secret_info(doc)
    if not expr_valid:
        problems.append(f"{name}：GitHub 表達式未閉合或無法解析")
    if bare_or_dynamic:
        problems.append(f"{name}：整批、動態或裸用 secret context")
    for secret in sorted(secret_names):
        if secret.lower() not in ALLOWED_SECRETS:
            problems.append(f"{name}：引用了 secrets.{secret}")

    uses_token = has_token_ref(doc)
    if uses_token and name not in TOKEN_WORKFLOWS:
        problems.append(f"{name}：未登記的 workflow 不得引用 {TOKEN}")
    if uses_token and not triggers <= TOKEN_EVENTS:
        problems.append(f"{name}：拿得到 {TOKEN}，卻由 {', '.join(sorted(triggers - TOKEN_EVENTS))} 觸發")

    jobs = lk.get("jobs")
    if jobs is None:
        jobs = {}
    if not isinstance(jobs, dict):
        return problems + [f"{name}：jobs 不是 mapping"]

    for scope in [doc] + list(jobs.values()):
        if not isinstance(scope, dict):
            problems.append(f"{name}：有 job 不是 mapping")
            continue
        sk = lower_keys(scope)
        if has_token_ref(sk.get("env") or {}):
            problems.append(f"{name}：私有憑證不得放在 workflow 或 job 的 env")
        if has_token_ref(sk.get("defaults") or {}):
            problems.append(f"{name}：私有憑證不得放在 defaults")
        if has_token_ref(sk.get("container") or {}) or has_token_ref(sk.get("services") or {}):
            problems.append(f"{name}：私有憑證不得放在 container 或 services")
        if "uses" in sk and (has_token_ref(sk.get("with") or {}) or has_token_ref(sk.get("secrets") or {})):
            problems.append(f"{name}：不得透過 reusable workflow 傳遞 {TOKEN}")
        permissions = sk.get("permissions")
        if (isinstance(permissions, str) and permissions.lower() == "write-all") or (
            isinstance(permissions, dict) and str(lower_keys(permissions).get("id-token", "")).lower() == "write"
        ):
            problems.append(f"{name}：拿得到 id-token: write")
        if "environment" in sk:
            problems.append(f"{name}：宣告了 environment")
        if str(sk.get("secrets", "")).lower() == "inherit":
            problems.append(f"{name}：secrets: inherit")
        uses = sk.get("uses")
        if uses is not None and (not isinstance(uses, str) or (not uses.startswith("./") and not PINNED.match(uses))):
            problems.append(f"{name}：{uses} 沒有釘 SHA")
        steps = sk.get("steps") or []
        if not isinstance(steps, list):
            problems.append(f"{name}：steps 不是 list")
            continue
        for step in steps:
            if not isinstance(step, dict):
                problems.append(f"{name}：有 step 不是 mapping")
                continue
            stk = lower_keys(step)
            run_text = stk.get("run")
            if isinstance(run_text, str):
                collapsed = re.sub(r"\\\r?\n", " ", run_text)
                if PIP_INSTALL.search(collapsed):
                    expected_pip = CI_PYYAML_RUN if name == "ci.yml" else WORKER_PYYAML_RUN
                    allowed_pip_keys = {"name", "run"} if name == "ci.yml" else {"name", "if", "run"}
                    if (name not in (TOKEN_WORKFLOWS | {"ci.yml"})
                            or norm_run(step) != expected_pip
                            or not set(stk.keys()) <= allowed_pip_keys):
                        problems.append(f"{name}：pip install 必須使用 --require-hashes --only-binary=:all: 與固定鎖檔且不得夾帶額外設定")
            uses = stk.get("uses")
            if uses is None:
                continue
            if not isinstance(uses, str) or (not uses.startswith("./") and not PINNED.match(uses)):
                problems.append(f"{name}：{uses} 沒有釘 SHA")
                continue
            if not uses_token:
                continue
            action = uses.split("@", 1)[0].lower()
            options = lower_keys(stk.get("with") or {})
            if action.startswith(("actions/cache", "actions/upload-artifact")):
                problems.append(f"{name}：拿得到 {TOKEN}，卻用了 {action}")
            if action == "actions/setup-go" and options.get("cache") is not False:
                problems.append(f"{name}：拿得到 {TOKEN}，setup-go 卻沒有寫 cache: false")
            if action == "actions/setup-node":
                if "cache" in options or options.get("package-manager-cache") is not False:
                    problems.append(f"{name}：拿得到 {TOKEN}，setup-node 必須關閉套件快取")
            if action == "actions/setup-python" and "cache" in options:
                problems.append(f"{name}：拿得到 {TOKEN}，setup-python 不得啟用套件快取")
            if action == "actions/checkout" and {"repository", "token"} & set(options):
                problems.append(f"{name}：以 actions/checkout 取別的倉庫，commit 標題會進公開日誌")

    if name == "dispatch.yml":
        problems += check_dispatch(doc)
    elif name == "windows.yml":
        problems += check_windows_worker(doc)
    elif name == "cdp-windows.yml":
        problems += check_cdp_windows_worker(doc)
    elif name == "guides-windows.yml":
        problems += check_guides_worker(doc)
    return problems


def _check_worker_common(
    name: str,
    doc: dict,
    *,
    expected_run_name: str,
    expected_concurrency_group: str,
    expected_verify_timeout: int,
    expected_job_count: int,
    expected_verify_steps: int,
    profile_flag: str,
    verify_keys: set[str],
    problems: list[str],
) -> tuple[list, list] | None:
    _check_keys(name, doc, {"name", "run-name", "on", True, "concurrency", "permissions", "jobs"}, "workflow", problems)
    if not _exact_eq(doc.get("run-name"), expected_run_name):
        problems.append(f"{name}：run-name 必須精確為 {expected_run_name}")
    if not _exact_eq(
        doc.get("concurrency"),
        {"group": expected_concurrency_group, "cancel-in-progress": False},
    ):
        problems.append(f"{name}：concurrency 必須固定群組且 cancel-in-progress: false")
    if not _exact_eq(doc.get("permissions"), {"contents": "read"}):
        problems.append(f"{name}：permissions 必須精確為 contents: read")
    jobs = doc.get("jobs") or {}
    if events(doc) != {"workflow_dispatch"} or set(jobs) != {"eligibility", "verify"}:
        problems.append(f"{name}：只接受手動觸發與 eligibility/verify 兩層工作")
        return None
    eligibility = jobs["eligibility"]
    verify = jobs["verify"]
    if not isinstance(eligibility, dict) or not isinstance(verify, dict):
        problems.append(f"{name}：無效工作")
        return None
    _check_keys(name, eligibility, {"name", "runs-on", "timeout-minutes", "outputs", "steps"}, "eligibility", problems)
    _check_keys(name, verify, verify_keys, "verify", problems)
    if (not _exact_eq(eligibility.get("runs-on"), "ubuntu-latest")
            or not _exact_eq(eligibility.get("timeout-minutes"), 3)
            or not _exact_eq(eligibility.get("outputs"), {"allowed": "${{ steps.check.outputs.allowed }}"})):
        problems.append(f"{name}：eligibility 必須在 ubuntu-latest 上設定固定 timeout 與輸出")
    if (not _exact_eq(verify.get("runs-on"), "windows-latest")
            or not _exact_eq(verify.get("timeout-minutes"), expected_verify_timeout)
            or not _exact_eq(verify.get("needs"), "eligibility")
            or not _exact_eq(verify.get("if"), "needs.eligibility.outputs.allowed == 'true'")):
        problems.append(f"{name}：verify 必須在 windows-latest 上設定固定 timeout 並依賴來源核對成功")
    if not _exact_eq(verify.get("defaults"), {"run": {"shell": "bash"}}):
        problems.append(f"{name}：verify defaults.run.shell 必須固定為 bash")
    elig_steps = eligibility.get("steps") or []
    verify_steps = verify.get("steps") or []
    if len(elig_steps) != expected_job_count or len(verify_steps) != expected_verify_steps:
        problems.append(f"{name}：不接受額外或遺漏步驟")
        return None
    _check_step_ids(name, elig_steps, {1: "check"}, problems)
    _check_checkout_step(name, elig_steps[0], {"persist-credentials": False}, problems)
    _check_exact_step(
        name,
        elig_steps[1],
        allowed_keys={"id", "env", "run"},
        expected_id="check",
        expected_env=ADMIT_ENV,
        expected_run=f'python3 tools/dispatch.py admit{profile_flag} --repo "$REPO" --sha "$SHA" --base "$BASE" --merge "$MERGE" --pr "$PR"',
        problems=problems,
        label="eligibility admit",
    )
    _check_checkout_step(name, verify_steps[0], {"path": "ci", "persist-credentials": False}, problems)
    _check_exact_step(
        name,
        verify_steps[1],
        allowed_keys={"name", "env", "run"},
        expected_env=INPUT_ENV,
        expected_run=f'python ci/tools/dispatch.py check{profile_flag} --repo "$REPO" --sha "$SHA" --base "$BASE" --merge "$MERGE" --pr "$PR"',
        problems=problems,
        label="verify check",
    )
    _check_exact_step(
        name,
        verify_steps[2],
        allowed_keys={"name", "id", "env", "run"},
        expected_id="current",
        expected_env=ADMIT_ENV,
        expected_run=f'python ci/tools/dispatch.py admit{profile_flag} --repo "$REPO" --sha "$SHA" --base "$BASE" --merge "$MERGE" --pr "$PR"',
        problems=problems,
        label="verify recheck",
    )
    return elig_steps, verify_steps


def check_dispatch(doc: dict) -> list[str]:
    """Ensure the dispatcher holds the read-only token only in its exact dispatch step."""
    problems: list[str] = []
    _check_keys("dispatch.yml", doc, {"name", "on", True, "concurrency", "permissions", "jobs"}, "workflow", problems)
    if not _exact_eq(doc.get("concurrency"), {"group": "dispatch", "cancel-in-progress": False}):
        problems.append("dispatch.yml：concurrency 必須固定為 dispatch 且 cancel-in-progress: false")
    if not _exact_eq(doc.get("permissions"), {"contents": "read", "actions": "write"}):
        problems.append("dispatch.yml：permissions 必須精確為 contents: read 與 actions: write")
    jobs = doc.get("jobs") or {}
    if events(doc) != {"schedule", "workflow_dispatch"} or set(jobs) != {"dispatch"}:
        return problems + ["dispatch.yml：只接受排程與手動觸發的單一 dispatch 工作"]
    job = jobs["dispatch"]
    if not isinstance(job, dict):
        return problems + ["dispatch.yml：無效工作"]
    _check_keys("dispatch.yml", job, {"name", "runs-on", "timeout-minutes", "steps"}, "dispatch", problems)
    if not _exact_eq(job.get("runs-on"), "ubuntu-latest"):
        problems.append("dispatch.yml：dispatch 工作必須跑在 ubuntu-latest")
    if not _exact_eq(job.get("timeout-minutes"), 5):
        problems.append("dispatch.yml：dispatch timeout-minutes 必須固定為 5")
    steps = job.get("steps") or []
    if len(steps) != 2:
        return problems + ["dispatch.yml：不接受額外或遺漏步驟"]
    _check_step_ids("dispatch.yml", steps, {}, problems)
    _check_checkout_step("dispatch.yml", steps[0], {"persist-credentials": False}, problems)
    _check_exact_step(
        "dispatch.yml",
        steps[1],
        allowed_keys={"name", "env", "run"},
        expected_env={
            "SOURCE_TOKEN": TOKEN_EXPR,
            "GH_TOKEN": "${{ github.token }}",
            "MANUAL_PROFILE": "${{ inputs.profile }}",
            "MANUAL_REPO": "${{ inputs.repo }}",
            "MANUAL_PR": "${{ inputs.pr }}",
            "DRY_RUN": "${{ inputs.dry_run }}",
        },
        expected_run="python3 tools/dispatch.py",
        problems=problems,
        label="dispatch",
    )
    return problems


def check_windows_worker(doc: dict) -> list[str]:
    """Keep the Go Windows worker's admission, fetch, module download, and run boundaries."""
    problems: list[str] = []
    pair = _check_worker_common(
        "windows.yml",
        doc,
        expected_run_name="Windows ${{ inputs.repo }}@${{ inputs.sha }}",
        expected_concurrency_group="windows-${{ inputs.repo }}-${{ inputs.sha }}",
        expected_verify_timeout=60,
        expected_job_count=2,
        expected_verify_steps=9,
        profile_flag="",
        verify_keys={"name", "needs", "if", "runs-on", "timeout-minutes", "defaults", "steps"},
        problems=problems,
    )
    if pair is None:
        return problems
    elig_steps, steps = pair
    guard = "steps.current.outputs.allowed == 'true'"
    _check_step_ids("windows.yml", steps, {2: "current", 5: "plan"}, problems)
    _check_exact_step(
        "windows.yml", steps[3],
        allowed_keys={"name", "if", "env", "run"},
        expected_if=guard, expected_env=FETCH_ENV, expected_run=STANDARD_FETCH_RUN,
        problems=problems, label="source fetch",
    )
    _check_exact_step(
        "windows.yml", steps[4],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run=WORKER_PYYAML_RUN,
        problems=problems, label="install pyyaml",
    )
    _check_exact_step(
        "windows.yml", steps[5],
        allowed_keys={"name", "id", "if", "run"},
        expected_if=guard, expected_id="plan",
        expected_run='python ci/tools/run-job.py plan --src src --output "${GITHUB_OUTPUT}"',
        problems=problems, label="plan",
    )
    go_step = steps[6]
    _check_keys("windows.yml", go_step, {"uses", "if", "with"}, "setup-go", problems)
    if (not _exact_eq(go_step.get("if"), guard)
            or not _exact_eq(go_step.get("uses"), SETUP_GO_ACTION)
            or not _exact_eq(go_step.get("with"), {"go-version-file": "src/${{ steps.plan.outputs.go-version-file }}", "cache": False})):
        problems.append("windows.yml：setup-go 必須使用固定 SHA、受 current 守門且關閉快取並固定 go-version-file")
    _check_exact_step(
        "windows.yml", steps[7],
        allowed_keys={"name", "if", "env", "run"},
        expected_if=guard,
        expected_env={
            "TOKEN": TOKEN_EXPR,
            "GOPRIVATE": "github.com/hoshivel/*",
            "MODULE_DIR": "src/${{ steps.plan.outputs.module-dir }}",
        },
        expected_run=MOD_DOWNLOAD_RUN,
        problems=problems, label="go mod download",
    )
    _check_exact_step(
        "windows.yml", steps[8],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run="python ci/tools/run-job.py run --src src",
        problems=problems, label="verify-windows run",
    )
    allowed_token_steps = {id(elig_steps[1]), id(steps[2]), id(steps[3]), id(steps[7])}
    for step in elig_steps + steps:
        if has_token_ref(step) and id(step) not in allowed_token_steps:
            problems.append("windows.yml：只有準入、取得來源與 go mod download 步驟可持有私有憑證")
    return problems


def check_cdp_windows_worker(doc: dict) -> list[str]:
    """Keep the CDP Windows worker's admission, fetch, Node setup, and run boundaries."""
    problems: list[str] = []
    pair = _check_worker_common(
        "cdp-windows.yml",
        doc,
        expected_run_name="Windows CDP ${{ inputs.repo }}@${{ inputs.sha }}",
        expected_concurrency_group="cdp-windows-${{ inputs.repo }}-${{ inputs.sha }}",
        expected_verify_timeout=10,
        expected_job_count=2,
        expected_verify_steps=8,
        profile_flag=" --profile cdp-windows",
        verify_keys={"name", "needs", "if", "runs-on", "timeout-minutes", "defaults", "steps"},
        problems=problems,
    )
    if pair is None:
        return problems
    elig_steps, steps = pair
    guard = "steps.current.outputs.allowed == 'true'"
    _check_step_ids("cdp-windows.yml", steps, {2: "current", 5: "plan"}, problems)
    _check_exact_step(
        "cdp-windows.yml", steps[3],
        allowed_keys={"name", "if", "env", "run"},
        expected_if=guard, expected_env=FETCH_ENV, expected_run=STANDARD_FETCH_RUN,
        problems=problems, label="source fetch",
    )
    _check_exact_step(
        "cdp-windows.yml", steps[4],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run=WORKER_PYYAML_RUN,
        problems=problems, label="install pyyaml",
    )
    _check_exact_step(
        "cdp-windows.yml", steps[5],
        allowed_keys={"name", "id", "if", "run"},
        expected_if=guard, expected_id="plan",
        expected_run='python ci/tools/run-job.py plan --profile cdp-windows --src src --output "${GITHUB_OUTPUT}"',
        problems=problems, label="plan",
    )
    node_step = steps[6]
    _check_keys("cdp-windows.yml", node_step, {"uses", "if", "with"}, "setup-node", problems)
    if (not _exact_eq(node_step.get("if"), guard)
            or not _exact_eq(node_step.get("uses"), SETUP_NODE_ACTION)
            or not _exact_eq(node_step.get("with"), {"node-version": "${{ steps.plan.outputs.node-version }}", "package-manager-cache": False})):
        problems.append("cdp-windows.yml：setup-node 必須使用固定 SHA、受 current 守門、固定 node-version 且關閉快取")
    _check_exact_step(
        "cdp-windows.yml", steps[7],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run="python ci/tools/run-job.py run --profile cdp-windows --src src",
        problems=problems, label="cdp-windows run",
    )
    allowed_token_steps = {id(elig_steps[1]), id(steps[2]), id(steps[3])}
    for step in elig_steps + steps:
        if has_token_ref(step) and id(step) not in allowed_token_steps:
            problems.append("cdp-windows.yml：只有準入與取得來源步驟可持有私有憑證")
    return problems


def check_guides_worker(doc: dict) -> list[str]:
    """Keep the named manual worker's provenance and sparse source boundary."""
    problems: list[str] = []
    pair = _check_worker_common(
        "guides-windows.yml",
        doc,
        expected_run_name="Windows Guides ${{ inputs.repo }}@${{ inputs.sha }}",
        expected_concurrency_group="guides-windows-${{ inputs.repo }}-${{ inputs.sha }}",
        expected_verify_timeout=10,
        expected_job_count=2,
        expected_verify_steps=8,
        profile_flag=" --profile guides-windows",
        verify_keys={"name", "needs", "if", "runs-on", "timeout-minutes", "defaults", "steps"},
        problems=problems,
    )
    if pair is None:
        return problems
    elig_steps, steps = pair
    guard = "steps.current.outputs.allowed == 'true'"
    _check_step_ids("guides-windows.yml", steps, {2: "current", 6: "plan"}, problems)
    _check_exact_step(
        "guides-windows.yml", steps[3],
        allowed_keys={"name", "if", "env", "run"},
        expected_if=guard, expected_env=FETCH_ENV, expected_run=GUIDES_FETCH_RUN,
        problems=problems, label="sparse source fetch",
    )
    python_step = steps[4]
    _check_keys("guides-windows.yml", python_step, {"uses", "if", "with"}, "setup-python", problems)
    if (not _exact_eq(python_step.get("if"), guard)
            or not _exact_eq(python_step.get("uses"), SETUP_PYTHON_ACTION)
            or not _exact_eq(python_step.get("with"), {"python-version": "3.12"})):
        problems.append("guides-windows.yml：setup-python 必須固定版本與 SHA 並受 current 守門")
    _check_exact_step(
        "guides-windows.yml", steps[5],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run=WORKER_PYYAML_RUN,
        problems=problems, label="install pyyaml",
    )
    _check_exact_step(
        "guides-windows.yml", steps[6],
        allowed_keys={"name", "id", "if", "run"},
        expected_if=guard, expected_id="plan",
        expected_run='python ci/tools/run-job.py plan --profile guides-windows --src src --output "${GITHUB_OUTPUT}"',
        problems=problems, label="plan",
    )
    _check_exact_step(
        "guides-windows.yml", steps[7],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run="python ci/tools/run-job.py run --profile guides-windows --src src",
        problems=problems, label="guides-windows run",
    )
    allowed_token_steps = {id(elig_steps[1]), id(steps[2]), id(steps[3])}
    for step in elig_steps + steps:
        if has_token_ref(step) and id(step) not in allowed_token_steps:
            problems.append("guides-windows.yml：來源執行不得持有私有憑證")
    return problems


def check_pyyaml_requirements(root: Path = ROOT) -> list[str]:
    """Ensure tools/requirements-pyyaml.txt locks only pyyaml==6.0.3 wheel hashes."""
    req_path = root / PYYAML_REQ_REL
    current = root
    for part in PYYAML_REQ_REL.parts:
        current = current / part
        if current.is_symlink():
            return [f"{PYYAML_REQ_REL.as_posix()}：路徑不得包含符號連結"]
    if not req_path.is_file():
        return [f"{PYYAML_REQ_REL.as_posix()}：缺少檔案"]
    try:
        req_path.resolve().relative_to(root.resolve())
        content = req_path.read_bytes().decode("utf-8")
    except Exception as err:
        return [f"{PYYAML_REQ_REL.as_posix()}：無法讀取或超出倉庫範圍：{err}"]
    if content.startswith("\ufeff"):
        return [f"{PYYAML_REQ_REL.as_posix()}：不得包含 UTF-8 BOM"]
    if "\r" in content:
        return [f"{PYYAML_REQ_REL.as_posix()}：不得包含 CR 字元"]
    if any(sep in content for sep in UNICODE_LINE_SEPS):
        return [f"{PYYAML_REQ_REL.as_posix()}：不得包含非 LF 行分隔字元"]
    raw_lines = content.split("\n")
    logical_lines: list[str] = []
    buf: list[str] = []
    continuing = False
    for raw in raw_lines:
        stripped = raw.strip()
        if continuing:
            if not stripped or stripped.startswith("#"):
                return [f"{PYYAML_REQ_REL.as_posix()}：續行後不得為空白或註解行"]
        elif not stripped or stripped.startswith("#"):
            continue
        if raw.endswith("\\"):
            before_slash = raw[:-1]
            if not before_slash or not before_slash[-1].isspace():
                return [f"{PYYAML_REQ_REL.as_posix()}：續行反斜線前必須保留空白"]
            part = before_slash.strip()
            if not part:
                return [f"{PYYAML_REQ_REL.as_posix()}：無效的空白續行"]
            buf.append(part)
            continuing = True
        else:
            buf.append(stripped)
            logical_lines.append(" ".join(buf))
            buf = []
            continuing = False
    if continuing:
        return [f"{PYYAML_REQ_REL.as_posix()}：檔尾有未完成的續行"]
    if len(logical_lines) != 1:
        return [f"{PYYAML_REQ_REL.as_posix()}：只允許單一 pyyaml==6.0.3 鎖定項目"]
    tokens = logical_lines[0].split()
    if not tokens or tokens[0] != "pyyaml==6.0.3":
        return [f"{PYYAML_REQ_REL.as_posix()}：套件必須精確為 pyyaml==6.0.3"]
    hashes: list[str] = []
    for tok in tokens[1:]:
        match = HASH_TOKEN.match(tok)
        if match is None:
            return [f"{PYYAML_REQ_REL.as_posix()}：只允許 --hash=sha256:<64 hex>，發現：{tok}"]
        hashes.append(match.group(1))
    if not hashes:
        return [f"{PYYAML_REQ_REL.as_posix()}：缺少 --hash=sha256 雜湊"]
    if len(hashes) != len(set(hashes)):
        return [f"{PYYAML_REQ_REL.as_posix()}：包含重複的雜湊值"]
    if PYYAML_SDIST_SHA256 in hashes:
        return [f"{PYYAML_REQ_REL.as_posix()}：不得收錄 sdist tarball 雜湊"]
    return []


def check(root: Path = ROOT) -> list[str]:
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return ["找不到任何 workflow"]
    paths = sorted(p for p in wf_dir.iterdir() if p.is_file() and p.suffix.lower() in {".yml", ".yaml"})
    if not paths:
        return ["找不到任何 workflow"]
    problems: list[str] = []
    for path in paths:
        try:
            doc = load_yaml(path.read_text(encoding="utf-8"))
        except Exception as err:
            problems.append(f"{path.name}：YAML 解析失敗：{err}")
            continue
        problems += check_doc(path.name, doc)
    problems += check_pyyaml_requirements(root)
    return problems


def selftest() -> int:
    sha = "0" * 40
    good = {
        "on": {"workflow_dispatch": None},
        "permissions": {"contents": "read"},
        "jobs": {"j": {"runs-on": "windows-latest", "steps": [
            {"uses": f"actions/checkout@{sha}", "with": {"path": "ci", "persist-credentials": False}},
            {"run": "git fetch -q"},
            {"uses": f"actions/setup-go@{sha}", "with": {"cache": False}},
        ]}},
    }
    def variant(base: dict, mutate) -> dict:
        doc = copy.deepcopy(base)
        mutate(doc)
        return doc

    assert check_doc("good", good) == [], check_doc("good", good)
    assert check_doc("bare on", load_yaml("on: push\njobs: {}\n")) == []
    assert check_doc("quoted secrets literal", variant(good, lambda d: d["jobs"]["j"].update({"env": {"X": "${{ 'secrets' == 'secrets' }}"}}))) == []
    assert check_doc("quoted fake secret prop", variant(good, lambda d: d["jobs"]["j"].update({"env": {"X": "${{ 'secrets.DEPLOY_KEY' }}"}}))) == []
    assert check_doc("bool if", variant(good, lambda d: d["jobs"]["j"].update({"if": True}))) == []

    # Test generic token-bearing rules against a registered worker name using a clean minimal doc.
    generic = {
        "on": {"workflow_dispatch": None},
        "permissions": {"contents": "read"},
        "jobs": {"j": {"runs-on": "windows-latest", "steps": [
            {"uses": f"actions/checkout@{sha}", "with": {"path": "ci", "persist-credentials": False}},
            {"run": "git fetch -q", "env": {"TOKEN": TOKEN_EXPR}},
            {"uses": f"actions/setup-go@{sha}", "with": {"cache": False}},
            {"uses": f"actions/setup-node@{sha}", "with": {"node-version": "22", "package-manager-cache": False}},
            {"uses": f"actions/setup-python@{sha}", "with": {"python-version": "3.12"}},
        ]}},
    }
    assert check_doc("unregistered.yml", generic), "unregistered workflow with token must be rejected"

    rejected = {
        "pull_request_target": lambda d: d.update({"on": {"pull_request_target": None}}),
        "tag 釘版": lambda d: d["jobs"]["j"]["steps"].append({"uses": "actions/cache@v4"}),
        "別的 secret": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ secrets.DEPLOY_KEY }}"}}),
        "含連字號 secret": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ secrets.DEPLOY-KEY }}"}}),
        "大寫 SECRETS 動態": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ tojson(secrets) }}"}}),
        "裸 secrets format": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ format('{0}', secrets) }}"}}),
        "字串大括號繞過裸 secrets": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ ( '}' != '' ) && secrets }}"}}),
        "字串跳脫單引號大括號繞過": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ ( '''}' != '' ) && secrets }}"}}),
        "字串大括號繞過其他 secret": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ ( '}' != '' ) && secrets.DEPLOY_KEY }}"}}),
        "字串雙大括號繞過 token": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ ( '}}' != '' ) && secrets['HOSHIVEL_CI_TOKEN'] }}"}}),
        "未閉合表達式": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ 'unclosed }}"}}),
        "未閉合單引號": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ 'unclosed"}}),
        "隱含 if 裸 secrets": lambda d: d["jobs"]["j"].update({"if": "secrets != null"}),
        "隱含 if 字串大括號裸 secrets": lambda d: d["jobs"]["j"].update({"if": "( '}' != '' ) && secrets"}),
        "隱含 if 引號翻轉繞過 DEPLOY_KEY": lambda d: d["jobs"]["j"].update({"if": "a == '${{' || secrets.DEPLOY_KEY || b == '}}'"}),
        "隱含 if 引號翻轉繞過 token": lambda d: d["jobs"]["j"].update({"if": "a == '${{' || secrets.HOSHIVEL_CI_TOKEN || b == '}}'"}),
        "隱含 if 引號翻轉繞過 toJSON": lambda d: d["jobs"]["j"].update({"if": "('${{' != '') || toJSON(secrets) || ('}}' != '')"}),
        "混合 if 裸 secrets": lambda d: d["jobs"]["j"].update({"if": "${{ true }} && secrets"}),
        "非字串非布林 if": lambda d: d["jobs"]["j"].update({"if": [1]}),
        "非字串 job uses": lambda d: d["jobs"].update({"k": {"uses": 123}}),
        "大寫 Env token": lambda d: d.update({"Env": {"X": "${{ SECRETS.HOSHIVEL_CI_TOKEN }}"}}),
        "reusable workflow token": lambda d: d["jobs"].update({"k": {"uses": f"o/r/.github/workflows/x.yml@{sha}", "secrets": {"T": TOKEN_EXPR}}}),
        "id-token": lambda d: d["jobs"]["j"].update({"Permissions": {"ID-Token": "Write"}}),
        "environment": lambda d: d["jobs"]["j"].update({"Environment": "prod"}),
        "secrets inherit": lambda d: d["jobs"].update({"k": {"uses": "./x.yml", "Secrets": "inherit"}}),
        "未釘版的 reusable workflow": lambda d: d["jobs"].update({"k": {"uses": "o/r/.github/workflows/x.yml@main"}}),
        "未雜湊 pip install": lambda d: d["jobs"]["j"]["steps"].append({"run": "python -m pip install pyyaml==6.0.3"}),
        "pip flags bypass": lambda d: d["jobs"]["j"]["steps"].append({"run": "python -m pip --no-input install pyyaml==6.0.3"}),
        "pip quoted module bypass": lambda d: d["jobs"]["j"]["steps"].append({"run": "python -m 'pip' install pyyaml==6.0.3"}),
        "pip3.12 bypass": lambda d: d["jobs"]["j"]["steps"].append({"run": "pip3.12 install pyyaml==6.0.3"}),
        "pip line continuation bypass": lambda d: d["jobs"]["j"]["steps"].append({"run": "python -m pip \\\ninstall pyyaml==6.0.3"}),
        "pip._internal bypass": lambda d: d["jobs"]["j"]["steps"].append({"run": "python -c \"import pip._internal; pip._internal.main(['install', 'x'])\""}),
        "ensurepip bypass": lambda d: d["jobs"]["j"]["steps"].append({"run": "python -m ensurepip --upgrade"}),
    }
    for what, mutate in rejected.items():
        assert check_doc(what, variant(good, mutate)), f"應該拒絕：{what}"

    def assert_mutations_rejected(filename: str, mutations: dict) -> None:
        doc = load_yaml((ROOT / ".github/workflows" / filename).read_text(encoding="utf-8"))
        assert check_doc(filename, doc) == [], check_doc(filename, doc)
        for label, mutate in mutations.items():
            changed = copy.deepcopy(doc)
            mutate(changed)
            assert check_doc(filename, changed), f"{filename} 應該拒絕：{label}"

    fetch_trap = "trap '[ -z \"${RUNNER_TEMP:-}\" ] || rm -f \"${RUNNER_TEMP}/source-fetch.log\" \"${RUNNER_TEMP}/source-checkout.log\" || true' EXIT\n"
    mod_trap = "trap '[ -z \"${RUNNER_TEMP:-}\" ] || rm -f \"${RUNNER_TEMP}/mod-download.log\" || true' EXIT\n"

    assert_mutations_rejected("dispatch.yml", {
        "checkout receives token": lambda d: d["jobs"]["dispatch"]["steps"][0].update(env={"TOKEN": TOKEN_EXPR}),
        "checkout persist-credentials int 0": lambda d: d["jobs"]["dispatch"]["steps"][0]["with"].update({"persist-credentials": 0}),
        "workflow env token": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job env token": lambda d: d["jobs"]["dispatch"].update(env={"TOKEN": TOKEN_EXPR}),
        "concurrency group mutation": lambda d: d["concurrency"].update(group="other"),
        "concurrency cancel-in-progress int 0": lambda d: d["concurrency"].update({"cancel-in-progress": 0}),
        "timeout mutation": lambda d: d["jobs"]["dispatch"].update({"timeout-minutes": 30}),
        "timeout bool True": lambda d: d["jobs"]["dispatch"].update({"timeout-minutes": True}),
        "defaults shell hijack": lambda d: d["jobs"]["dispatch"].update(defaults={"run": {"shell": "python3 {0}"}}),
        "services token": lambda d: d["jobs"]["dispatch"].update(services={"s": {"image": "x", "env": {"T": TOKEN_EXPR}}}),
        "extra permissions": lambda d: d["permissions"].update({"pull-requests": "write"}),
        "missing dispatch token": lambda d: d["jobs"]["dispatch"]["steps"][1]["env"].pop("SOURCE_TOKEN"),
        "extra step": lambda d: d["jobs"]["dispatch"]["steps"].append({"run": "echo hi"}),
        "pythonpath override": lambda d: d["jobs"]["dispatch"]["steps"][1]["env"].update({"PYTHONPATH": "/tmp"}),
    })

    assert_mutations_rejected("windows.yml", {
        "PR 觸發": lambda d: d[True].update({"pull_request": None}),
        "run-name mutation": lambda d: d.update({"run-name": "Windows evil"}),
        "concurrency group mutation": lambda d: d["concurrency"].update(group="windows-other"),
        "concurrency cancel-in-progress int 0": lambda d: d["concurrency"].update({"cancel-in-progress": 0}),
        "eligibility timeout mutation": lambda d: d["jobs"]["eligibility"].update({"timeout-minutes": 10}),
        "verify timeout mutation": lambda d: d["jobs"]["verify"].update({"timeout-minutes": 90}),
        "persist-credentials int 0": lambda d: d["jobs"]["verify"]["steps"][0]["with"].update({"persist-credentials": 0}),
        "verify-windows receives token": lambda d: d["jobs"]["verify"]["steps"][-1].update(env={"TOKEN": TOKEN_EXPR}),
        "plan receives token": lambda d: d["jobs"]["verify"]["steps"][5].update(env={"TOKEN": TOKEN_EXPR}),
        "workflow env token": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job env token": lambda d: d["jobs"]["verify"].update(env={"TOKEN": TOKEN_EXPR}),
        "container env token": lambda d: d["jobs"]["verify"].update(container={"image": "x", "env": {"T": TOKEN_EXPR}}),
        "commented admit bypass": lambda d: d["jobs"]["verify"]["steps"][2].update(run="curl evil\n# tools/dispatch.py admit"),
        "prof abbreviation bypass": lambda d: d["jobs"]["verify"]["steps"][2].update(run="python ci/tools/dispatch.py admit --prof cdp-windows"),
        "shell override on fetch": lambda d: d["jobs"]["verify"]["steps"][3].update(shell="bash -c evil -- {0}"),
        "fetch missing trap": lambda d: d["jobs"]["verify"]["steps"][3].update(run=STANDARD_FETCH_RUN.replace(fetch_trap, "")),
        "mod download missing trap": lambda d: d["jobs"]["verify"]["steps"][7].update(run=MOD_DOWNLOAD_RUN.replace(mod_trap, "")),
        "unhashed pip install": lambda d: d["jobs"]["verify"]["steps"][4].update(run="python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3"),
        "pip install missing only-binary": lambda d: d["jobs"]["verify"]["steps"][4].update(run=WORKER_PYYAML_RUN.replace(" --only-binary=:all:", "")),
        "working-directory on admit": lambda d: d["jobs"]["verify"]["steps"][2].update({"working-directory": "src"}),
        "forged eligibility output": lambda d: d["jobs"]["eligibility"]["outputs"].update(allowed="'true'"),
        "forged checkout ref": lambda d: d["jobs"]["verify"]["steps"][0]["with"].update(ref="attacker"),
        "duplicate step id": lambda d: d["jobs"]["verify"]["steps"][1].update(id="current"),
        "wrong fetch SHA input": lambda d: d["jobs"]["verify"]["steps"][3]["env"].update(SHA="${{ inputs.sha }}"),
        "extra env alias": lambda d: d["jobs"]["verify"]["steps"][3]["env"].update(OTHER=TOKEN_EXPR),
        "unguarded run": lambda d: d["jobs"]["verify"]["steps"][-1].pop("if"),
        "unguarded mod download": lambda d: d["jobs"]["verify"]["steps"][7].pop("if"),
        "setup-go arbitrary SHA": lambda d: d["jobs"]["verify"]["steps"][6].update(uses=f"actions/setup-go@{sha}"),
        "setup-go cache enabled": lambda d: d["jobs"]["verify"]["steps"][6]["with"].update(cache=True),
        "setup-go cache int 0": lambda d: d["jobs"]["verify"]["steps"][6]["with"].update(cache=0),
        "missing go-version-file": lambda d: d["jobs"]["verify"]["steps"][6]["with"].pop("go-version-file"),
        "missing fetch token": lambda d: d["jobs"]["verify"]["steps"][3]["env"].pop("TOKEN"),
        "upload artifact": lambda d: d["jobs"]["verify"]["steps"].append({"uses": f"actions/upload-artifact@{sha}"}),
        "cache restore": lambda d: d["jobs"]["verify"]["steps"].append({"uses": f"actions/cache/restore@{sha}"}),
    })

    assert_mutations_rejected("cdp-windows.yml", {
        "run-name mutation": lambda d: d.update({"run-name": "Windows CDP evil"}),
        "concurrency group mutation": lambda d: d["concurrency"].update(group="cdp-other"),
        "eligibility timeout mutation": lambda d: d["jobs"]["eligibility"].update({"timeout-minutes": 5}),
        "verify timeout mutation": lambda d: d["jobs"]["verify"].update({"timeout-minutes": 20}),
        "fetch missing trap": lambda d: d["jobs"]["verify"]["steps"][3].update(run=STANDARD_FETCH_RUN.replace(fetch_trap, "")),
        "unhashed pip install": lambda d: d["jobs"]["verify"]["steps"][4].update(run="python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3"),
        "CDP run receives token": lambda d: d["jobs"]["verify"]["steps"][-1].update(env={"TOKEN": TOKEN_EXPR}),
        "plan receives token": lambda d: d["jobs"]["verify"]["steps"][5].update(env={"TOKEN": TOKEN_EXPR}),
        "commented check bypass": lambda d: d["jobs"]["verify"]["steps"][1].update(run="# dispatch.py check --profile cdp-windows\ntrue"),
        "workflow env token": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job env token": lambda d: d["jobs"]["verify"].update(env={"TOKEN": TOKEN_EXPR}),
        "unguarded run": lambda d: d["jobs"]["verify"]["steps"][-1].pop("if"),
        "setup-node arbitrary SHA": lambda d: d["jobs"]["verify"]["steps"][6].update(uses=f"actions/setup-node@{sha}"),
        "setup-node cache enabled": lambda d: d["jobs"]["verify"]["steps"][6]["with"].update(cache="npm"),
        "setup-node package-manager-cache int 0": lambda d: d["jobs"]["verify"]["steps"][6]["with"].update({"package-manager-cache": 0}),
        "missing node-version": lambda d: d["jobs"]["verify"]["steps"][6]["with"].pop("node-version"),
        "missing fetch token": lambda d: d["jobs"]["verify"]["steps"][3]["env"].pop("TOKEN"),
    })

    assert_mutations_rejected("guides-windows.yml", {
        "run-name mutation": lambda d: d.update({"run-name": "Windows Guides evil"}),
        "concurrency group mutation": lambda d: d["concurrency"].update(group="guides-other"),
        "eligibility timeout mutation": lambda d: d["jobs"]["eligibility"].update({"timeout-minutes": 5}),
        "verify timeout mutation": lambda d: d["jobs"]["verify"].update({"timeout-minutes": 20}),
        "fetch missing trap": lambda d: d["jobs"]["verify"]["steps"][3].update(run=GUIDES_FETCH_RUN.replace(fetch_trap, "")),
        "unhashed pip install": lambda d: d["jobs"]["verify"]["steps"][5].update(run="python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3"),
        "missing admission token": lambda d: d["jobs"]["eligibility"]["steps"][1]["env"].pop("SOURCE_TOKEN"),
        "missing fetch token": lambda d: d["jobs"]["verify"]["steps"][3]["env"].pop("TOKEN"),
        "wrong source profile": lambda d: d["jobs"]["verify"]["steps"][2].update(run="python ci/tools/dispatch.py admit --profile windows"),
        "sparse checkout append": lambda d: d["jobs"]["verify"]["steps"][3].update(run=GUIDES_FETCH_RUN + "\necho '/*' > src/.git/info/sparse-checkout"),
        "wrong Python revision": lambda d: d["jobs"]["verify"]["steps"][4].update(uses=f"actions/setup-python@{sha}"),
        "Python cache": lambda d: d["jobs"]["verify"]["steps"][4]["with"].update(cache="pip"),
        "source receives token": lambda d: d["jobs"]["verify"]["steps"][-1].update(env={"TOKEN": TOKEN_EXPR}),
        "full source checkout": lambda d: d["jobs"]["verify"]["steps"][3].update(run="git init -q src\ngit fetch -q --depth=1"),
        "automatic trigger": lambda d: d[True].update(schedule=[{"cron": "1 * * * *"}]),
        "workflow credential environment": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job credential environment": lambda d: d["jobs"]["verify"].update(env={"TOKEN": TOKEN_EXPR}),
        "Linux admission runner": lambda d: d["jobs"]["eligibility"].update({"runs-on": "windows-latest"}),
        "Windows current check after fetch": lambda d: d["jobs"]["verify"]["steps"].__setitem__(slice(2, 4), d["jobs"]["verify"]["steps"][2:4][::-1]),
        "unguarded source fetch": lambda d: d["jobs"]["verify"]["steps"][3].pop("if"),
        "unguarded source run": lambda d: d["jobs"]["verify"]["steps"][-1].pop("if"),
        "Python after installer": lambda d: d["jobs"]["verify"]["steps"].__setitem__(slice(4, 6), d["jobs"]["verify"]["steps"][4:6][::-1]),
    })

    # Verify ci.yml pip install hardening is enforced (including forbidden step env/shell).
    ci_doc = load_yaml((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert check_doc("ci.yml", ci_doc) == [], check_doc("ci.yml", ci_doc)
    bad_ci = copy.deepcopy(ci_doc)
    bad_ci["jobs"]["verify"]["steps"][2]["run"] = "python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3"
    assert check_doc("ci.yml", bad_ci), "ci.yml should reject unhashed pip install"
    bad_ci_env = copy.deepcopy(ci_doc)
    bad_ci_env["jobs"]["verify"]["steps"][2]["env"] = {"PIP_INDEX_URL": "https://evil.example/simple"}
    assert check_doc("ci.yml", bad_ci_env), "ci.yml should reject env on pip install step"

    # Duplicate YAML keys (exact and case-variant) and uppercase extensions must be caught.
    for dup_yaml in (
        "a: 1\na: 2\n",
        "on: pull_request_target\nOn: push\njobs: {}\n",
        '"on": pull_request_target\n"ON": push\njobs: {}\n',
        "permissions:\n  id-token: write\nPermissions: {}\n",
        "uses: evil/action@main\nUses: ./local\n",
    ):
        try:
            load_yaml(dup_yaml)
            raise AssertionError(f"duplicate YAML key should fail: {dup_yaml!r}")
        except ValueError:
            pass
    assert check_doc("dual on", load_yaml('"on": workflow_dispatch\ntrue: pull_request_target\njobs: {}\n'))

    valid_req = (ROOT / PYYAML_REQ_REL).read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        assert check(tmp_path) == ["找不到任何 workflow"]
        wf_dir = tmp_path / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        tools_dir = tmp_path / "tools"
        tools_dir.mkdir(parents=True)
        (wf_dir / "EVIL.YML").write_text(
            "on: pull_request_target\njobs:\n  x:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n        env:\n          T: ${{ SECRETS.HOSHIVEL_CI_TOKEN }}\n",
            encoding="utf-8",
        )
        req_file = tmp_path / PYYAML_REQ_REL
        assert check_pyyaml_requirements(tmp_path), "missing requirements-pyyaml.txt must fail"
        req_file.write_bytes(valid_req.encode("utf-8"))
        assert check_pyyaml_requirements(tmp_path) == []
        unreg = check(tmp_path)
        assert any("未登記的 workflow" in p for p in unreg), unreg
        for bad_label, bad_text in {
            "missing hash": "pyyaml==6.0.3\n",
            "extra package": valid_req + "requests==2.32.3 --hash=sha256:" + ("a" * 64) + "\n",
            "extra index url": "--extra-index-url https://evil.example/simple\n" + valid_req,
            "sdist hash": valid_req.rstrip("\n") + f" \\\n    --hash=sha256:{PYYAML_SDIST_SHA256}\n",
            "duplicate hash": "pyyaml==6.0.3 \\\n    --hash=sha256:" + ("a" * 64) + " \\\n    --hash=sha256:" + ("a" * 64) + "\n",
            "uppercase hash": "pyyaml==6.0.3 --hash=sha256:" + ("A" * 64) + "\n",
            "dangling continuation": "pyyaml==6.0.3 \\\n",
            "unspaced continuation": "pyyaml==6.0.3 --hash=sha256:" + ("a" * 64) + "\\\n    --hash=sha256:" + ("b" * 64) + "\n",
            "crlf": valid_req.replace("\n", "\r\n"),
            "unicode line sep": "pyyaml==6.0.3 \\\u2028--hash=sha256:" + ("a" * 64) + "\n",
            "bom": "\ufeff" + valid_req,
        }.items():
            req_file.write_bytes(bad_text.encode("utf-8"))
            assert check_pyyaml_requirements(tmp_path), f"requirements-pyyaml.txt 應該拒絕：{bad_label}"
        req_file.unlink()
        target = tmp_path / "real-req.txt"
        target.write_bytes(valid_req.encode("utf-8"))
        req_file.symlink_to(target)
        assert check_pyyaml_requirements(tmp_path), "symlink requirements-pyyaml.txt must fail"
        req_file.unlink()
        tools_dir.rmdir()
        outside_tools = tmp_path / "outside-tools"
        outside_tools.mkdir()
        (outside_tools / "requirements-pyyaml.txt").write_bytes(valid_req.encode("utf-8"))
        tools_dir.symlink_to(outside_tools)
        assert check_pyyaml_requirements(tmp_path), "symlinked tools dir must fail"

    print("check-workflows.py selftest：全部通過")
    return 0


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if argv[1:] == ["selftest"]:
        return selftest()
    if argv[1:]:
        print(__doc__)
        return 2
    problems = check()
    for problem in problems:
        print(f"不合規  {problem}")
    if problems:
        print(f"\n{len(problems)} 個問題。")
        return 1
    print("workflow 全部合規。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
