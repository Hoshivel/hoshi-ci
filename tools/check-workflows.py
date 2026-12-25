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
SETUP_PYTHON_ACTION = "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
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
SECRET_REF = re.compile(r"\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
DYNAMIC_SECRETS = re.compile(
    r"\bsecrets\s*\[|\btojson\s*\(\s*secrets\b|\bformat\s*\([^)]*\bsecrets\b",
    re.IGNORECASE,
)
BARE_SECRETS_EXPR = re.compile(r"\$\{\{[^}]*\bsecrets\b(?!\s*\.[A-Za-z_])", re.IGNORECASE)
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
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"重複的 YAML 鍵：{key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_no_dupes,
)


def load_yaml(text: str) -> object:
    return yaml.load(text, Loader=_StrictSafeLoader)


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
    for value in strings(node):
        if any(s.lower() == TOKEN_LOWER for s in SECRET_REF.findall(value)):
            return True
        if DYNAMIC_SECRETS.search(value) or BARE_SECRETS_EXPR.search(value):
            return True
    return False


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
    if step.get("uses") != CHECKOUT_ACTION or step.get("with") != expected_with:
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
    if expected_env is not None and step.get("env") != expected_env:
        problems.append(f"{name}：{label} 的 env 不符合固定白名單")
    if expected_if is not None and step.get("if") != expected_if:
        problems.append(f"{name}：{label} 缺少或篡改 if 守門")
    if expected_id is not None and step.get("id") != expected_id:
        problems.append(f"{name}：{label} 的 id 必須為 {expected_id}")


def check_doc(name: str, doc: object) -> list[str]:
    if not isinstance(doc, dict):
        return [f"{name}：不是 mapping"]
    problems: list[str] = []
    text = list(strings(doc))
    lk = lower_keys(doc)

    try:
        triggers = events(doc)
    except ValueError as err:
        return [f"{name}：{err}"]
    for event in sorted(triggers & FORBIDDEN_EVENTS):
        problems.append(f"{name}：掛了 {event}")

    for value in text:
        if DYNAMIC_SECRETS.search(value) or BARE_SECRETS_EXPR.search(value):
            problems.append(f"{name}：整批、動態或裸用 secret context")
        for secret in SECRET_REF.findall(value):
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
        if isinstance(uses, str) and not uses.startswith("./") and not PINNED.match(uses):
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
    expected_job_count: int,
    expected_verify_steps: int,
    profile_flag: str,
    verify_keys: set[str],
    problems: list[str],
) -> tuple[list, list] | None:
    _check_keys(name, doc, {"name", "run-name", "on", True, "concurrency", "permissions", "jobs"}, "workflow", problems)
    if doc.get("permissions") != {"contents": "read"}:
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
    if (eligibility.get("runs-on") != "ubuntu-latest"
            or eligibility.get("outputs") != {"allowed": "${{ steps.check.outputs.allowed }}"}):
        problems.append(f"{name}：eligibility 必須在 ubuntu-latest 上將 steps.check.outputs.allowed 傳給 verify")
    if (verify.get("runs-on") != "windows-latest"
            or verify.get("needs") != "eligibility"
            or verify.get("if") != "needs.eligibility.outputs.allowed == 'true'"):
        problems.append(f"{name}：verify 必須在 windows-latest 上依賴來源核對成功")
    if verify.get("defaults") != {"run": {"shell": "bash"}}:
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
    if doc.get("permissions") != {"contents": "read", "actions": "write"}:
        problems.append("dispatch.yml：permissions 必須精確為 contents: read 與 actions: write")
    jobs = doc.get("jobs") or {}
    if events(doc) != {"schedule", "workflow_dispatch"} or set(jobs) != {"dispatch"}:
        return problems + ["dispatch.yml：只接受排程與手動觸發的單一 dispatch 工作"]
    job = jobs["dispatch"]
    if not isinstance(job, dict):
        return problems + ["dispatch.yml：無效工作"]
    _check_keys("dispatch.yml", job, {"name", "runs-on", "timeout-minutes", "steps"}, "dispatch", problems)
    if job.get("runs-on") != "ubuntu-latest":
        problems.append("dispatch.yml：dispatch 工作必須跑在 ubuntu-latest")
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
        expected_run="python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3",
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
    if (go_step.get("if") != guard
            or not str(go_step.get("uses", "")).startswith("actions/setup-go@")
            or go_step.get("with") != {"go-version-file": "src/${{ steps.plan.outputs.go-version-file }}", "cache": False}):
        problems.append("windows.yml：setup-go 必須受 current 守門且關閉快取並固定 go-version-file")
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
        expected_run="python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3",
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
    if (node_step.get("if") != guard
            or not str(node_step.get("uses", "")).startswith("actions/setup-node@")
            or node_step.get("with") != {"node-version": "${{ steps.plan.outputs.node-version }}", "package-manager-cache": False}):
        problems.append("cdp-windows.yml：setup-node 必須受 current 守門、固定 node-version 且關閉快取")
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
    if (python_step.get("if") != guard
            or python_step.get("uses") != SETUP_PYTHON_ACTION
            or python_step.get("with") != {"python-version": "3.12"}):
        problems.append("guides-windows.yml：setup-python 必須固定版本與 SHA 並受 current 守門")
    _check_exact_step(
        "guides-windows.yml", steps[5],
        allowed_keys={"name", "if", "run"},
        expected_if=guard,
        expected_run="python -m pip install --disable-pip-version-check --quiet pyyaml==6.0.3",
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
    assert check_doc("good", good) == [], check_doc("good", good)
    assert check_doc("bare on", load_yaml("on: push\njobs: {}\n")) == []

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

    def variant(base: dict, mutate) -> dict:
        doc = copy.deepcopy(base)
        mutate(doc)
        return doc

    rejected = {
        "pull_request_target": lambda d: d.update({"on": {"pull_request_target": None}}),
        "tag 釘版": lambda d: d["jobs"]["j"]["steps"].append({"uses": "actions/cache@v4"}),
        "別的 secret": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ secrets.DEPLOY_KEY }}"}}),
        "大寫 SECRETS 動態": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ tojson(secrets) }}"}}),
        "裸 secrets format": lambda d: d["jobs"]["j"].update({"env": {"X": "${{ format('{0}', secrets) }}"}}),
        "大寫 Env token": lambda d: d.update({"Env": {"X": "${{ SECRETS.HOSHIVEL_CI_TOKEN }}"}}),
        "reusable workflow token": lambda d: d["jobs"].update({"k": {"uses": f"o/r/.github/workflows/x.yml@{sha}", "secrets": {"T": TOKEN_EXPR}}}),
        "id-token": lambda d: d["jobs"]["j"].update({"Permissions": {"ID-Token": "Write"}}),
        "environment": lambda d: d["jobs"]["j"].update({"Environment": "prod"}),
        "secrets inherit": lambda d: d["jobs"].update({"k": {"uses": "./x.yml", "Secrets": "inherit"}}),
        "未釘版的 reusable workflow": lambda d: d["jobs"].update({"k": {"uses": "o/r/.github/workflows/x.yml@main"}}),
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

    assert_mutations_rejected("dispatch.yml", {
        "checkout receives token": lambda d: d["jobs"]["dispatch"]["steps"][0].update(env={"TOKEN": TOKEN_EXPR}),
        "workflow env token": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job env token": lambda d: d["jobs"]["dispatch"].update(env={"TOKEN": TOKEN_EXPR}),
        "defaults shell hijack": lambda d: d["jobs"]["dispatch"].update(defaults={"run": {"shell": "python3 {0}"}}),
        "services token": lambda d: d["jobs"]["dispatch"].update(services={"s": {"image": "x", "env": {"T": TOKEN_EXPR}}}),
        "extra permissions": lambda d: d["permissions"].update({"pull-requests": "write"}),
        "missing dispatch token": lambda d: d["jobs"]["dispatch"]["steps"][1]["env"].pop("SOURCE_TOKEN"),
        "extra step": lambda d: d["jobs"]["dispatch"]["steps"].append({"run": "echo hi"}),
        "pythonpath override": lambda d: d["jobs"]["dispatch"]["steps"][1]["env"].update({"PYTHONPATH": "/tmp"}),
    })

    assert_mutations_rejected("windows.yml", {
        "PR 觸發": lambda d: d[True].update({"pull_request": None}),
        "verify-windows receives token": lambda d: d["jobs"]["verify"]["steps"][-1].update(env={"TOKEN": TOKEN_EXPR}),
        "plan receives token": lambda d: d["jobs"]["verify"]["steps"][5].update(env={"TOKEN": TOKEN_EXPR}),
        "workflow env token": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job env token": lambda d: d["jobs"]["verify"].update(env={"TOKEN": TOKEN_EXPR}),
        "container env token": lambda d: d["jobs"]["verify"].update(container={"image": "x", "env": {"T": TOKEN_EXPR}}),
        "commented admit bypass": lambda d: d["jobs"]["verify"]["steps"][2].update(run="curl evil\n# tools/dispatch.py admit"),
        "prof abbreviation bypass": lambda d: d["jobs"]["verify"]["steps"][2].update(run="python ci/tools/dispatch.py admit --prof cdp-windows"),
        "shell override on fetch": lambda d: d["jobs"]["verify"]["steps"][3].update(shell="bash -c evil -- {0}"),
        "working-directory on admit": lambda d: d["jobs"]["verify"]["steps"][2].update({"working-directory": "src"}),
        "forged eligibility output": lambda d: d["jobs"]["eligibility"]["outputs"].update(allowed="'true'"),
        "forged checkout ref": lambda d: d["jobs"]["verify"]["steps"][0]["with"].update(ref="attacker"),
        "duplicate step id": lambda d: d["jobs"]["verify"]["steps"][1].update(id="current"),
        "wrong fetch SHA input": lambda d: d["jobs"]["verify"]["steps"][3]["env"].update(SHA="${{ inputs.sha }}"),
        "extra env alias": lambda d: d["jobs"]["verify"]["steps"][3]["env"].update(OTHER=TOKEN_EXPR),
        "unguarded run": lambda d: d["jobs"]["verify"]["steps"][-1].pop("if"),
        "unguarded mod download": lambda d: d["jobs"]["verify"]["steps"][7].pop("if"),
        "setup-go cache enabled": lambda d: d["jobs"]["verify"]["steps"][6]["with"].update(cache=True),
        "missing go-version-file": lambda d: d["jobs"]["verify"]["steps"][6]["with"].pop("go-version-file"),
        "missing fetch token": lambda d: d["jobs"]["verify"]["steps"][3]["env"].pop("TOKEN"),
        "upload artifact": lambda d: d["jobs"]["verify"]["steps"].append({"uses": f"actions/upload-artifact@{sha}"}),
        "cache restore": lambda d: d["jobs"]["verify"]["steps"].append({"uses": f"actions/cache/restore@{sha}"}),
    })

    assert_mutations_rejected("cdp-windows.yml", {
        "CDP run receives token": lambda d: d["jobs"]["verify"]["steps"][-1].update(env={"TOKEN": TOKEN_EXPR}),
        "plan receives token": lambda d: d["jobs"]["verify"]["steps"][5].update(env={"TOKEN": TOKEN_EXPR}),
        "commented check bypass": lambda d: d["jobs"]["verify"]["steps"][1].update(run="# dispatch.py check --profile cdp-windows\ntrue"),
        "workflow env token": lambda d: d.update(env={"TOKEN": TOKEN_EXPR}),
        "job env token": lambda d: d["jobs"]["verify"].update(env={"TOKEN": TOKEN_EXPR}),
        "unguarded run": lambda d: d["jobs"]["verify"]["steps"][-1].pop("if"),
        "setup-node cache enabled": lambda d: d["jobs"]["verify"]["steps"][6]["with"].update(cache="npm"),
        "missing node-version": lambda d: d["jobs"]["verify"]["steps"][6]["with"].pop("node-version"),
        "missing fetch token": lambda d: d["jobs"]["verify"]["steps"][3]["env"].pop("TOKEN"),
    })

    assert_mutations_rejected("guides-windows.yml", {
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

    # Duplicate YAML keys and uppercase extensions must be caught.
    try:
        load_yaml("a: 1\na: 2\n")
        raise AssertionError("duplicate YAML key should fail")
    except ValueError:
        pass
    assert check_doc("dual on", load_yaml('"on": workflow_dispatch\ntrue: pull_request_target\njobs: {}\n'))

    with tempfile.TemporaryDirectory() as tmp:
        assert check(Path(tmp)) == ["找不到任何 workflow"]
        wf_dir = Path(tmp) / ".github" / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "EVIL.YML").write_text(
            "on: pull_request_target\njobs:\n  x:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n        env:\n          T: ${{ SECRETS.HOSHIVEL_CI_TOKEN }}\n",
            encoding="utf-8",
        )
        unreg = check(Path(tmp))
        assert any("未登記的 workflow" in p for p in unreg), unreg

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
