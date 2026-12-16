#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
将 Azure DevOps 公开构建产物（MSIX / appxbundle）镜像同步到 GitHub Releases。

原理：项目的构建产物是公开可匿名访问的，代码仓库本身就在 GitHub，
因此只需要一个「搬运工」定期把新构建的安装包发布到 GitHub Releases，
即可在不重建 UWP 构建流水线的前提下恢复 GitHub 上的安装包下载。

用法见根目录 README.md。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# ----------------------------- 配置（环境变量） -----------------------------
ORG = os.getenv("AZURE_ORG", "wherewhere")
PROJECT = os.getenv("AZURE_PROJECT", "6dd98078-6d2b-4e03-b844-789ee64b9685")
ADO = f"https://dev.azure.com/{ORG}/{PROJECT}/_apis"
ARTIFACT_NAME = os.getenv("ARTIFACT_NAME", "MSIX Package")

GH_API = "https://api.github.com"
GH_UPLOADS = "https://uploads.github.com"
REPO = os.environ["GITHUB_REPOSITORY"]          # owner/repo，由 Actions 自动注入
TOKEN = os.environ["GITHUB_TOKEN"]              # 由 Actions 自动注入

MAX_BUILDS = int(os.getenv("MAX_BUILDS", "10"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "3"))
# 按 Azure 构建定义 ID 过滤：10=Coolapk-UWP（主版），5=Coolapk-Lite（轻量版），
# 留空=不过滤。拆成两个 GitHub 仓库时，各填一个 ID 即可精确隔离，互不串包。
# 每个 ADO build 只属于一个定义、只产一个产品，因此这是最可靠的拆分维度。
AZURE_DEFINITION_ID = os.getenv("AZURE_DEFINITION_ID", "").strip()
# 是否额外打包一个保留目录结构的「一键安装套件」zip（含脚本+Dependencies），
# 这样用户下载后右键 Install.ps1 即可一键装好依赖与证书。强烈建议开启。
MAKE_INSTALL_KIT = os.getenv("MAKE_INSTALL_KIT", "true").lower() in ("1", "true", "yes")
# 按架构拆分：每个架构发一个「常规包」（主包+资源包+该架构依赖+证书+脚本，~20 MiB），
# 首次安装与更新通用；外加一个全架构「综合性 appx」兜底。不再单独发单架构 appx / 资源包，
# 避免「单包更新不带资源包」的资源缺失与版本匹配问题。实测 bundle 内每个 appx 自带独立签名。
SPLIT_ARCH = os.getenv("SPLIT_ARCH", "true").lower() in ("1", "true", "yes")
PRODUCT_FILTER = os.getenv("PRODUCT_FILTER", "").strip()   # 如 Coolapk / CoolapkLite，留空表示全部
UPLOAD_CERT = os.getenv("UPLOAD_CERT", "true").lower() in ("1", "true", "yes")
UPLOAD_SYMBOLS = os.getenv("UPLOAD_SYMBOLS", "false").lower() in ("1", "true", "yes")
DRY_RUN = os.getenv("DRY_RUN", "false").lower() in ("1", "true", "yes")
# 保活：在仓库内保留最近一次版本的原始产物 zip，配合 workflow 定期 commit，
# 产生 repository activity，防止 schedule 因 60 天无活动被 GitHub 停用。
# 留空字符串路径即关闭；留一份文件不占下载量，仅占少量仓库存储。
SNAPSHOT_DIR = os.getenv("SNAPSHOT_DIR", "").strip()
# 快照最多保留几份历史版本（默认 2：最新 + 上一个，兼顾回滚与体积）
SNAPSHOT_KEEP = max(1, int(os.getenv("SNAPSHOT_KEEP", "2")))

UA = {"User-Agent": "ado-to-github-release/1.0"}
SUMMARY = os.environ.get("GITHUB_STEP_SUMMARY", "")


# ------------------------------- HTTP 工具 ---------------------------------
def open_url(u: str, *, accept: str = "application/json", auth: bool = False, timeout: int = 120):
    headers = dict(UA)
    headers["Accept"] = accept
    if auth:
        headers["Authorization"] = f"Bearer {TOKEN}"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    return urllib.request.urlopen(urllib.request.Request(u, headers=headers), timeout=timeout)


def get_json(u: str, *, auth: bool = False):
    with open_url(u, auth=auth) as r:
        return json.load(r)


# ---------------------------- Azure DevOps ---------------------------------
def ado_builds() -> list[dict]:
    """取最近若干个成功构建（公开项目，无需认证）。

    azure-pipelines 有两个构建定义：10=Coolapk-UWP，5=Coolapk-Lite。
    若设置 AZURE_DEFINITION_ID，只保留该定义的构建——这是拆分两个仓库的最可靠维度。
    """
    q = urllib.parse.urlencode({
        "resultFilter": "succeeded",
        "$top": MAX_BUILDS,
        "api-version": "7.1",
    })
    builds = get_json(f"{ADO}/build/builds?{q}")["value"]
    if AZURE_DEFINITION_ID:
        builds = [b for b in builds if str(b.get("definition", {}).get("id")) == AZURE_DEFINITION_ID]
    return builds


def get_artifact(build_id: int) -> dict | None:
    data = get_json(f"{ADO}/build/builds/{build_id}/artifacts?api-version=7.1")
    return next((a for a in data["value"] if a["name"] == ARTIFACT_NAME), None)


def download_and_extract(art: dict, dest: Path) -> None:
    """下载产物 zip 并解压到 dest（单文件下载参数会被 Azure DevOps 忽略，只能整包下载）。"""
    dl = art["resource"]["downloadUrl"]
    zpath = dest.with_suffix(".zip")
    print(f"    下载产物 {art['name']} ...", flush=True)
    with open_url(dl, accept="application/zip", timeout=600) as r, open(zpath, "wb") as f:
        shutil.copyfileobj(r, f, length=1024 * 1024)
    print(f"    解压 {zpath.stat().st_size / 1024 / 1024:.1f} MiB ...", flush=True)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(dest)
    zpath.unlink()


# ------------------------------- GitHub ------------------------------------
def gh_existing_releases() -> dict[str, dict]:
    """返回 {tag: release}，release 中带 id 与已上传的 asset 文件名集合。"""
    result: dict[str, dict] = {}
    page = 1
    while True:
        data = get_json(f"{GH_API}/repos/{REPO}/releases?per_page=100&page={page}", auth=True)
        if not data:
            break
        for r in data:
            result[r["tag_name"]] = {
                "id": r["id"],
                "assets": {a["name"] for a in r.get("assets", [])},
            }
        if len(data) < 100:
            break
        page += 1
    return result


def gh_create_release(tag: str, name: str, body: str) -> dict:
    payload = json.dumps({
        "tag_name": tag,
        "name": name,
        "body": body,
        "draft": False,
        "prerelease": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{GH_API}/repos/{REPO}/releases",
        data=payload,
        method="POST",
        headers={
            **UA,
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def gh_set_latest(release_id: int) -> None:
    """把指定 Release 设为 Latest（GitHub 会自动取消其它 Release 的 Latest 标记）。

    PATCH /repos/{owner}/{repo}/releases/{id} 的 make_latest=true 是幂等的：
    重复调用只会把 Latest 转移到该 Release，不会产生副作用。
    """
    req = urllib.request.Request(
        f"{GH_API}/repos/{REPO}/releases/{release_id}",
        data=json.dumps({"make_latest": "true"}).encode("utf-8"),
        method="PATCH",
        headers={
            **UA,
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        r.read()


def gh_upload_asset(release_id: int, path: Path) -> None:
    """以二进制方式上传 release asset，失败按指数退避重试。"""
    u = (f"{GH_UPLOADS}/repos/{REPO}/releases/{release_id}"
         f"/assets?name={urllib.parse.quote(path.name)}")
    size = path.stat().st_size
    payload = path.read_bytes()
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(
            u,
            data=payload,
            method="POST",
            headers={
                **UA,
                "Authorization": f"Bearer {TOKEN}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                r.read()
            print(f"    已上传 {path.name} ({size / 1024 / 1024:.1f} MiB)", flush=True)
            return
        except urllib.error.HTTPError as e:
            # 同名 asset 已存在 → 视为成功（补齐场景下可重复运行）
            if e.code == 422:
                print(f"    已存在同名 asset，跳过 {path.name}", flush=True)
                return
            last_err = e
        except Exception as e:
            last_err = e
        if attempt < MAX_RETRIES:
            wait = 2 ** (attempt - 1)
            print(f"    上传失败，{wait}s 后重试（{attempt}/{MAX_RETRIES}）：{last_err}", flush=True)
            time.sleep(wait)
    raise RuntimeError(f"上传 {path.name} 失败（已重试 {MAX_RETRIES} 次）：{last_err}")


# ------------------------------- 业务逻辑 ----------------------------------
# 一键安装套件：保留这些脚本/目录的相对结构。
# appxsym（调试符号，~117 MiB）与 TelemetryDependencies（VS 遥测）刻意排除。
KIT_SCRIPT_FILES = ("Install.ps1", "Add-AppDevPackage.ps1")
KIT_DIRS = ("Add-AppDevPackage.resources", "Dependencies")


def product_of(path: Path) -> str:
    # 取到第一个 '_' 前的完整产品名。产物格式为 {产品}_{版本}_...，
    # 这样 CoolapkUWP.Feature2_... 识别为 CoolapkUWP.Feature2，
    # 不再被截断成 CoolapkUWP 而混入主版仓库。
    m = re.match(r"([^_]+)", path.name)
    return m.group(1) if m else "Coolapk"


def package_install_kit(extract: Path, bundles: list[Path]) -> list[Path]:
    """把每个产品目录打包成一个保留目录结构的安装套件 zip，返回路径列表。

    Add-AppDevPackage.ps1 依赖 Dependencies\\<架构>\\ 的相对目录结构定位依赖包，
    所以必须整体打 zip，不能把 appx 拆成扁平 asset。
    """
    kits: list[Path] = []
    for base in sorted({p.parent for p in bundles}):
        kit_path = base.parent / f"{base.name}.zip"
        with zipfile.ZipFile(kit_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            # 该产品目录下的 bundle + 证书
            for p in sorted(base.iterdir()):
                if p.is_file() and p.suffix.lower() in (".appxbundle", ".msixbundle", ".cer"):
                    z.write(p, p.name)
            # 脚本入口
            for fname in KIT_SCRIPT_FILES:
                f = base / fname
                if f.is_file():
                    z.write(f, fname)
            # 本地化资源 + 依赖目录（完整保留相对结构）
            for dname in KIT_DIRS:
                d = base / dname
                if d.is_dir():
                    for f in sorted(d.rglob("*")):
                        if f.is_file():
                            z.write(f, f.relative_to(base).as_posix())
        kits.append(kit_path)
    return kits


# ---------------------------- 按架构拆分 ------------------------------------
# bundle 内 appx 命名：CoolapkLite_<ver>_x86/appx、_x64、_ARM、_ARM64；
# 资源包：_language-<lang>.appx、_scale-<n>.appx（不属于某个架构，所有架构共用）。
ARCH_CANON = {"x86": "x86", "x64": "x64", "arm": "ARM", "arm64": "ARM64"}
_RESOURCE_RE = re.compile(r"_(language|scale)-", re.I)
_ARCH_RE = re.compile(r"_(x86|x64|arm|arm64)\.(appx|msix)$", re.I)

# 单架构安装脚本模板。用占位符替换而非 f-string，避免 PowerShell 的 {} 转义问题。
ARCH_INSTALL_PS = r'''#requires -Version 5.1
# Auto-generated by the mirror repo. Installs only the __ARCH__ architecture.
# Double-click Install.bat to run; do NOT right-click this file
# (Windows default execution policy blocks unsigned .ps1 files).
# NOTE: this file is pure ASCII on purpose - Windows PowerShell 5.1 reads .ps1
# as the system ANSI code page, so non-ASCII characters would break parsing.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

# Trusting the cert and installing framework dependencies requires admin rights.
$wp = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $wp.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process powershell.exe "-NoProfile -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`"" -Verb RunAs
    exit
}

# 1) Trust the signing certificate (self-signed, not in the default trust chain)
$cer = Get-ChildItem -Filter *.cer | Select-Object -First 1
if ($cer) {
    Write-Host "Importing certificate $($cer.Name) ..."
    certutil -addstore -f TrustedPeople $cer.FullName
}

# 2) Framework dependencies (only this architecture)
Get-ChildItem 'Dependencies\__ARCHDIR__\*' -ErrorAction SilentlyContinue | Where-Object { $_.Extension -in '.appx','.msix' } | ForEach-Object {
    Write-Host "Installing dependency $($_.Name) ..."
    try { Add-AppxPackage -Path $_.FullName -ForceApplicationShutdown -ErrorAction Stop }
    catch { Write-Host "  Already installed or skipped: $($_.Name)" }
}

# 3) Main app package (self-signed, can be installed on its own)
$main = Get-ChildItem | Where-Object { $_.Extension -in '.appx','.msix' -and $_.Name -notmatch '_(language|scale)-' } | Select-Object -First 1
if (-not $main) { throw 'Main app package not found' }
Write-Host "Installing $($main.Name) ..."
Add-AppxPackage -Path $main.FullName -ForceApplicationShutdown

# 4) Language / scale resources (optional; main package already has defaults)
Get-ChildItem | Where-Object { $_.Extension -in '.appx','.msix' -and $_.Name -match '_(language|scale)-' } | ForEach-Object {
    try { Add-AppxPackage -Path $_.FullName -ErrorAction SilentlyContinue } catch {}
}

Write-Host "Done. Press any key to exit..."
Read-Host
'''

# 双击入口：bat 不受执行策略限制，用 Bypass 调起 ps1；ps1 内部会自行拉 UAC 提权。
# ASCII 纯文本 + CRLF，避免中文路径/编码问题；双击即可，无需右键选 PowerShell。
ARCH_INSTALL_BAT = '@echo off\r\n' \
    'cd /d "%~dp0"\r\n' \
    'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install.ps1"\r\n'


def unbundle(bundle: Path, dest: Path) -> tuple[dict[str, Path], list[Path]]:
    """解出 appxbundle 内的 appx，返回 ({架构: 主appx}, [资源appx...])。

    实测每个内部 appx 都含 AppxSignature.p7x（独立签名），因此脱离 bundle 后仍可安装。
    """
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(bundle) as z:
        for i in z.infolist():
            if i.filename.lower().endswith((".appx", ".msix")):
                (dest / Path(i.filename).name).write_bytes(z.read(i))
    mains: dict[str, Path] = {}
    resources: list[Path] = []
    for p in sorted(list(dest.glob("*.appx")) + list(dest.glob("*.msix"))):
        if _RESOURCE_RE.search(p.name):
            resources.append(p)
            continue
        m = _ARCH_RE.search(p.name)
        if m:
            mains[ARCH_CANON[m.group(1).lower()]] = p
    return mains, resources


def package_arch_kits(extract: Path, bundles: list[Path]) -> tuple[list[Path], dict[str, dict[str, str]]]:
    """为每个架构生成一个「常规包」（一次性装齐，首次安装与更新通用）。

    每个套件内含：单架构主包 + 全部资源包 + 本架构 3 个依赖 + 证书 + 专用脚本。
    这样每次安装都是完整安装，不依赖旧资源包，彻底避免「单架构 appx + 旧资源包」
    的版本不匹配问题。

    返回 (套件列表, {产品: {架构: 套件名}})。不再单独产出单架构 appx 或资源包。
    """
    kits: list[Path] = []
    index: dict[str, dict[str, str]] = {}
    for bundle in bundles:
        base = bundle.parent
        with tempfile.TemporaryDirectory(prefix="unbundle-") as td:
            mains, resources = unbundle(bundle, Path(td))
            if not mains:
                continue
            prod = product_of(bundle)
            entry = index.setdefault(prod, {})
            for arch, main in sorted(mains.items()):
                # 常规包：主包 + 共用资源包 + 本架构依赖 + 证书 + 专用脚本
                kit_name = f"{main.stem}.zip"
                kit = base / kit_name
                with zipfile.ZipFile(kit, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                    z.write(main, main.name)
                    for r in resources:
                        z.write(r, r.name)
                    for c in sorted(base.glob("*.cer")):
                        if product_of(c) == prod:
                            z.write(c, c.name)
                    # 依赖目录名大小写与 bundle 内主包不同：arm/arm64 小写，x86/x64 一致。
                    # 用不区分大小写的实际目录名，保证脚本能定位到依赖。
                    depdir = next(
                        (d for d in sorted((base / "Dependencies").glob("*"))
                         if d.is_dir() and d.name.lower() == arch.lower()),
                        None,
                    )
                    dep_rel = None
                    if depdir:
                        for d in sorted(list(depdir.glob("*.appx")) + list(depdir.glob("*.msix"))):
                            z.write(d, f"Dependencies/{depdir.name}/{d.name}")
                        dep_rel = depdir.name
                    script = (ARCH_INSTALL_PS.replace("__ARCH__", arch)
                              .replace("__ARCHDIR__", dep_rel or arch.lower()))
                    z.writestr("Install.ps1", script)
                    z.writestr("Install.bat", ARCH_INSTALL_BAT)
                kits.append(kit)
                entry[arch] = kit_name
    return kits, index


def pick_bundles(root: Path) -> list[Path]:
    bundles = sorted(root.rglob("*.appxbundle")) + sorted(root.rglob("*.msixbundle"))
    if PRODUCT_FILTER:
        # 精确匹配产品名（CoolapkUWP / CoolapkLite），避免 "Coolapk" 误匹配两者
        bundles = [p for p in bundles if product_of(p) == PRODUCT_FILTER]
    return bundles


def pick_extras(root: Path, bundles: list[Path]) -> list[Path]:
    """证书与符号文件始终按安装包的产品前缀过滤，避免误发其他产品的文件。"""
    prefixes = {product_of(p) for p in bundles}
    extras: list[Path] = []
    if UPLOAD_CERT:
        extras += [p for p in sorted(root.rglob("*.cer")) if product_of(p) in prefixes]
    if UPLOAD_SYMBOLS:
        extras += [p for p in sorted(root.rglob("*.appxsym")) if product_of(p) in prefixes]
    return extras


def build_body(build: dict) -> str:
    """Release 正文：提交说明 + 源码元信息；安装与文件清单指向 README。"""
    ti = build.get("triggerInfo", {})
    msg = (ti.get("ci.message") or "N/A").splitlines()[0].strip()
    sha = ti.get("ci.sourceSha") or "N/A"
    branch = ti.get("ci.sourceBranch") or "N/A"
    finish = build.get("finishTime") or "N/A"
    web = build.get("_links", {}).get("web", {}).get("href", "")
    build_ref = (f"[#{build['id']}（{build['buildNumber']}）]({web})"
                 if web else f"#{build['id']}（{build['buildNumber']}）")
    readme = f"https://github.com/{REPO}#安装与更新"
    return "\n".join([
        msg,
        "",
        f"- 构建：{build_ref}",
        f"  - 源提交：`{sha}`",
        f"  - 源分支：`{branch}`",
        f"  - 完成时间：{finish}",
        "",
        "> [!TIP]",
        f"> 安装步骤、文件清单与架构选择见 [README 的「安装与更新」章节]({readme})。",
    ])


def sha256_of(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def write_snapshot(build: dict, assets: list[Path], tag: str) -> Path | None:
    """在仓库内写一份「最近一次版本」清单（不含二进制本体），供保活 commit。

    真实安装包已存于 GitHub Release（持久存储）。这里只记录版本/来源/校验和，
    让仓库有可读的更新痕迹并产生 repository activity，同时避免把 195 MiB 二进制
    塞进 git 导致仓库永久膨胀。返回写入的文件路径；未配置 SNAPSHOT_DIR 时返回 None。
    """
    if not SNAPSHOT_DIR:
        return None
    snap = Path(SNAPSHOT_DIR)
    snap.mkdir(parents=True, exist_ok=True)
    ti = build.get("triggerInfo", {})
    web = build.get("_links", {}).get("web", {}).get("href", "")
    lines = [
        "# 最近一次同步的版本",
        "",
        "> 由同步脚本自动生成，仅用于记录同步痕迹与保活。安装包本体请到 "
        f"[Releases](https://github.com/{REPO}/releases/tag/{tag}) 下载。",
        "",
        f"- Release tag：`{tag}`",
        f"- 构建号：{build['buildNumber']}（ADO #{build['id']}）",
        f"- 源提交：`{ti.get('ci.sourceSha', 'N/A')}`",
        f"- 提交说明：{ti.get('ci.message', 'N/A')}",
        f"- 构建结果页：{web}",
        f"- 同步时间：{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
        "",
        "## 本次发布的 asset（SHA-256）",
        "",
        "| 文件 | 大小 (MiB) | SHA-256 |",
        "| --- | --- | --- |",
    ]
    for p in sorted(assets, key=lambda x: x.name):
        lines.append(f"| `{p.name}` | {p.stat().st_size / 1024 / 1024:.2f} | "
                     f"`{sha256_of(p)}` |")
    out = snap / "LATEST.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 控制快照历史份数：目录内按 buildId 归档，仅保留最新 N 份清单
    archive = snap / "history"
    archive.mkdir(exist_ok=True)
    (archive / f"{tag}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    hist = sorted(archive.glob("ado-*.md"),
                  key=lambda p: int(p.stem.split("-")[-1]) if p.stem.split("-")[-1].isdigit() else 0)
    for old in hist[:-SNAPSHOT_KEEP]:
        old.unlink()
    return out


def is_complete_release(assets: set[str], split_arch: bool = True,
                        make_kit: bool = True) -> bool:
    """Release 是否完整，决定能否跳过（避免每次重复下载 200+ MiB）。

    拆架构模式下，常规包是唯一安装入口，必须至少有一个；
    由于 bundle 先于 kit 上传，若中断在两者之间会只剩 bundle，此时判为不完整并补齐。
    """
    kits = [n for n in assets if n.endswith(".zip")]
    bundles = [n for n in assets if n.endswith((".appxbundle", ".msixbundle"))]
    if split_arch:
        return bool(kits)
    # 老模式（未拆架构）：bundle 必有；若开了 make_kit 还应含安装套件
    if make_kit:
        return bool(bundles) and bool(kits)
    return bool(bundles)


def main() -> int:
    builds = ado_builds()
    existing = gh_existing_releases()
    added = 0       # 新建 Release 数
    repaired = 0    # 补齐 asset 的已有 Release 数
    # 最近一次成功处理的版本（用于保活打卡时透传版本信息）
    last_build: dict | None = None
    last_tag = ""
    # 本轮涉及的 release id，用于把最大 build id 对应的那条设为 Latest。
    # 由于 publish 顺序是「新→旧」，最后发布的是最旧的一条，GitHub 默认会把它
    # 误标为 Latest；这里显式纠正，让 Latest 永远指向最高版本。
    seen_releases: dict[int, int] = {}   # build_id -> release_id

    with tempfile.TemporaryDirectory(prefix="ado-sync-") as tmp:
        root = Path(tmp)
        for build in builds:
            bid = build["id"]
            tag = f"ado-{bid}"
            rel = existing.get(tag)

            # 已有 Release：只有当它缺少安装包时才重新下载补齐；
            # 完整则直接跳过，避免每次都下载 200+ MiB。
            if rel is not None and is_complete_release(rel["assets"], SPLIT_ARCH, MAKE_INSTALL_KIT):
                print(f"[跳过] {tag} 已发布且含安装包", flush=True)
                seen_releases[bid] = rel["id"]
                continue

            art = get_artifact(bid)
            if art is None:
                print(f"[跳过] build {bid} 没有名为 {ARTIFACT_NAME!r} 的产物", flush=True)
                continue

            extract = root / str(bid)
            extract.mkdir()
            download_and_extract(art, extract)

            bundles = pick_bundles(extract)
            if not bundles:
                print(f"[跳过] build {bid} 产物中没有匹配的安装包", flush=True)
                shutil.rmtree(extract, ignore_errors=True)
                continue

            name = (f"{'_'.join(sorted({product_of(p) for p in bundles}))} "
                    f"{build['buildNumber']} (ADO #{bid})")
            # 拆架构（默认）：每个架构一个「常规包」（内含主程序+资源+依赖+证书+脚本），
            # 首次安装与更新通用；再加一个全架构「综合性 appx」兜底。共 4+1+1=6 个 asset。
            # 关闭时回退到旧行为：全架构 bundle + 全架构安装套件。
            if SPLIT_ARCH:
                kits, _ = package_arch_kits(extract, bundles)
                extras = pick_extras(extract, bundles)
                # 常规包 + 综合性 appx（bundle）+ 证书；不再单独发 appx/资源包
                assets = kits + bundles + extras
            else:
                assets = bundles + pick_extras(extract, bundles)
                if MAKE_INSTALL_KIT:
                    assets += package_install_kit(extract, bundles)
            body = build_body(build)

            if DRY_RUN:
                action = "补齐" if rel is not None else "创建"
                print(f"[试运行] 将{action} Release {tag}：{name}", flush=True)
                for p in assets:
                    print(f"    - {p.name}", flush=True)
            else:
                if rel is None:
                    print(f"[发布] 创建 Release {tag}：{name}", flush=True)
                    created = gh_create_release(tag, name, body)
                    # GitHub 新建 Release 返回的 assets 是对象列表，统一成文件名集合
                    rel = {"id": created["id"],
                           "assets": {a["name"] for a in created.get("assets", [])}}
                    seen_releases[bid] = created["id"]
                    added += 1
                else:
                    print(f"[补齐] Release {tag} 缺少安装包，补传 assets", flush=True)
                    seen_releases[bid] = rel["id"]
                    repaired += 1

                already = rel["assets"]
                for p in assets:
                    if p.name in already:
                        print(f"    已存在，跳过 {p.name}", flush=True)
                        continue
                    gh_upload_asset(rel["id"], p)
                # 更新内存中的已上传集合，供后续构建判断
                rel["assets"].update(p.name for p in assets)

                # 保活：记录最近一次发布的版本清单（只写文本，不含二进制本体）。
                # builds 已按时间倒序，只有最新那条会成为「最近一次」，后续更旧的
                # 构建不覆盖它，因此这里用 bid >= 已记录的 id 判断。
                if last_build is None or bid >= last_build["id"]:
                    snap = write_snapshot(build, assets, tag)
                    if snap:
                        print(f"[保活] 已更新快照清单 {snap}", flush=True)
                    last_build, last_tag = build, tag

            shutil.rmtree(extract, ignore_errors=True)

    # 纠正 Latest：把所有已发布 Release 中 build id 最大的那条设为 Latest。
    # 不依赖发布顺序，也不管是新建还是跳过——每次运行都校准一次，幂等。
    if seen_releases and not DRY_RUN:
        max_bid = max(seen_releases)
        try:
            gh_set_latest(seen_releases[max_bid])
            print(f"[Latest] 已将 build #{max_bid} 的 Release 设为 Latest", flush=True)
        except Exception as e:
            print(f"[Latest] 设置 Latest 失败（不影响产物）：{e}", flush=True)

    lines = [f"### ADO → GitHub Releases 同步", "",
             f"- 新建 Release：**{added}**", f"- 补齐 Release：**{repaired}**"]
    msg = "\n".join(lines) + "\n"
    print(msg)
    if SUMMARY:
        with open(SUMMARY, "a", encoding="utf-8") as f:
            f.write(msg)

    # 透传给 workflow 的保活步骤（GITHUB_OUTPUT 由 Actions 注入）
    gout = os.environ.get("GITHUB_OUTPUT", "")
    if gout:
        def emit(k: str, v: str) -> None:
            with open(gout, "a", encoding="utf-8") as f:
                f.write(f"{k}={v}\n")
        emit("new_releases", str(added + repaired))
        if last_build:
            emit("latest_build", str(last_build["id"]))
            emit("latest_version", last_build["buildNumber"])
            emit("latest_commit", last_build.get("triggerInfo", {}).get("ci.sourceSha", ""))
            emit("latest_tag", last_tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
