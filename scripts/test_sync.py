#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync.py 的本地自测：mock 掉 GitHub API，验证三种场景。

不访问网络、不需要真实 Token，直接运行：
    python scripts/test_sync.py
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import sync  # noqa: E402


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class FakeGitHub:
    """模拟 GitHub Releases API 的最小内存实现。"""

    def __init__(self):
        self.releases: dict[str, dict] = {}   # tag -> {id, tag_name, assets:[{name}]}
        self.next_id = 1
        self.upload_calls = []
        self.kits: dict[str, bytes] = {}      # kit 文件名 -> 内容

    def list_releases(self):
        return [
            {"id": r["id"], "tag_name": tag,
             "assets": [{"name": a["name"]} for a in r["assets"]]}
            for tag, r in self.releases.items()
        ]

    def create_release(self, tag, name, body):
        r = {"id": self.next_id, "tag_name": tag, "name": name,
             "body": body, "assets": []}
        self.next_id += 1
        self.releases[tag] = r
        return r

    def upload(self, release_id, name, payload=b""):
        self.upload_calls.append(name)
        for r in self.releases.values():
            if r["id"] == release_id:
                if any(a["name"] == name for a in r["assets"]):
                    return  # 同名已存在
                r["assets"].append({"name": name})
                if name.endswith(".zip"):
                    r["kit_payload"] = payload
                    self.kits[name] = payload
                return
        raise KeyError(release_id)


def make_fake_bundle() -> bytes:
    """构造结构真实的迷你 appxbundle：4 架构主包 + 资源包，各自带独立签名。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for arch in ("x86", "x64", "ARM", "ARM64"):
            pkg = io.BytesIO()
            with zipfile.ZipFile(pkg, "w") as p:
                p.writestr("AppxManifest.xml", "<Package/>")
                p.writestr("AppxSignature.p7x", b"SIG")
                p.writestr("resources.pri", b"PRI")
            z.writestr(f"CoolapkLite_1.2.3.4_{arch}.appx", pkg.getvalue())
        for res in ("language-en", "scale-100"):
            pkg = io.BytesIO()
            with zipfile.ZipFile(pkg, "w") as p:
                p.writestr("AppxManifest.xml", "<Package/>")
                p.writestr("AppxSignature.p7x", b"SIG")
            z.writestr(f"CoolapkLite_1.2.3.4_{res}.appx", pkg.getvalue())
        z.writestr("AppxMetadata/AppxBundleManifest.xml", "<Bundle/>")
        z.writestr("AppxSignature.p7x", b"SIG")
    return buf.getvalue()


def make_fake_zip() -> bytes:
    """模拟真实产物：_Test 目录 + bundle + 证书 + 4 架构依赖 + 脚本 + 资源。"""
    buf = io.BytesIO()
    base = "AppxPackages/CoolapkLite_1.2.3.4_Test/"
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(base + "CoolapkLite_1.2.3.4_x86_x64_ARM_ARM64.appxbundle", make_fake_bundle())
        z.writestr(base + "CoolapkLite_1.2.3.4_x86_x64_ARM_ARM64.cer", b"CERT")
        z.writestr(base + "Install.ps1", b"script")
        z.writestr(base + "Add-AppDevPackage.ps1", b"script")
        z.writestr(base + "Add-AppDevPackage.resources/en-US/Add-AppDevPackage.psd1", b"loc")
        for arch in ("x86", "x64", "arm", "arm64"):   # 真实产物中 arm/arm64 为小写
            z.writestr(base + f"Dependencies/{arch}/Microsoft.NET.Native.Runtime.2.2.appx", b"dep")
            z.writestr(base + f"Dependencies/{arch}/Microsoft.VCLibs.{arch}.14.00.appx", b"dep")
        z.writestr("TelemetryDependencies/telemetry.dll", b"junk")
        z.writestr(base + "CoolapkLite_1.2.3.4_x64.appxsym", b"sym")
    return buf.getvalue()


def build_payload(bid: int) -> dict:
    return {
        "id": bid,
        "buildNumber": f"2026121{bid}.1",
        "definition": {"id": 10 if bid % 2 else 5},
        "triggerInfo": {"ci.sourceSha": "abc123", "ci.sourceBranch": "refs/heads/revived",
                        "ci.message": "测试提交", "ci.triggerRepository": "Coolapk-UWP/Coolapk-UWP"},
        "_links": {"web": {"href": f"https://dev.azure.com/.../{bid}"}},
        "finishTime": "2026-12-11T05:49:35.6586515Z",
    }


ORIGINAL_ADO_BUILDS = None  # 保存原始函数，供过滤测试使用


def install_mocks(fake_gh: FakeGitHub, zip_bytes: bytes, builds: list[dict]):
    """ monkey-patch sync 模块的网络函数，避免真实请求。 """
    global ORIGINAL_ADO_BUILDS
    if ORIGINAL_ADO_BUILDS is None:
        ORIGINAL_ADO_BUILDS = sync.ado_builds
    sync.ado_builds = lambda: builds
    sync.get_artifact = lambda bid: {
        "name": "MSIX Package",
        "resource": {"downloadUrl": "https://fake/download.zip"},
    }

    def fake_download_and_extract(art, dest):
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
            z.extractall(dest)

    sync.download_and_extract = fake_download_and_extract
    sync.gh_existing_releases = lambda: {
        r["tag_name"]: {"id": r["id"],
                        "assets": {a["name"] for a in r["assets"]}}
        for r in fake_gh.list_releases()
    }

    def fake_create(tag, name, body):
        return fake_gh.create_release(tag, name, body)

    sync.gh_create_release = fake_create
    sync.gh_upload_asset = lambda rid, path: fake_gh.upload(rid, path.name, path.read_bytes())
    sync.DRY_RUN = False


def check(cond: bool, label: str):
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    if not cond:
        raise AssertionError(label)


def main():
    zip_bytes = make_fake_zip()
    builds = [build_payload(4827), build_payload(4826)]
    fake = FakeGitHub()
    install_mocks(fake, zip_bytes, builds)

    print("\n场景 1：全新同步（默认按架构拆分）")
    sync.main()
    check("ado-4827" in fake.releases, "创建了 ado-4827")
    check("ado-4826" in fake.releases, "创建了 ado-4826")
    names = [a["name"] for a in fake.releases["ado-4827"]["assets"]]
    kits = [n for n in names if n.endswith(".zip")]
    check(len(names) == 6, "每个 Release 恰好 6 个 asset")
    check(len(kits) == 4, "含 4 个架构常规包")
    check(sum(1 for n in names if n.endswith(".appxbundle")) == 1, "含 1 个综合性 appx")
    check(any(n.endswith(".cer") for n in names), "含证书")
    # 不再单独发单架构 appx / 资源包
    check(not any(n.endswith(".appx") for n in names), "不单独发单架构 appx / 资源包")
    body = fake.releases["ado-4827"]["body"]
    lines = body.splitlines()
    check(lines[0] == "测试提交", "正文首行为提交说明")
    check(any("- 构建：[#4827（" in L and "](https://dev.azure.com/.../4827)" in L for L in lines),
          "构建号带 ADO 链接")
    check("- 源提交：`abc123`" in body, "源提交为完整 SHA")
    check("- 源分支：`refs/heads/revived`" in body, "含源分支")
    check("- 完成时间：2026-12-11T05:49:35.6586515Z" in body, "含完成时间")
    check("> [!TIP]" in body and "#安装与更新" in body, "TIP 指向 README")
    check("*.zip" not in body and "*.appxbundle" not in body, "正文不列任何产物清单")
    check("镜像发布" not in body, "正文不含镜像/更新说明（已移入 README）")

    # x64 套件：主包/依赖/资源/脚本齐全，且脚本指向正确架构
    k64 = next(n for n in kits if n.endswith("_x64.zip"))
    with zipfile.ZipFile(io.BytesIO(fake.kits[k64])) as kz:
        knames = kz.namelist()
        ps = kz.read("Install.ps1").decode("utf-8")
    check(any(n.endswith("_x64.appx") for n in knames), "x64 套件含 x64 主包")
    check(any(n.startswith("Dependencies/x64/") for n in knames), "x64 套件含 x64 依赖")
    check(not any(n.startswith("Dependencies/arm64/") for n in knames), "x64 套件不含其他架构依赖")
    check(any("language-" in n for n in knames), "套件含语言资源包")
    check("Dependencies\\x64\\" in ps, "脚本指向 x64 依赖目录")
    check("__ARCH" not in ps, "脚本占位符已全部替换")
    check(not any(n.endswith(".appxsym") for n in knames), "套件排除符号文件")
    check(not any("Telemetry" in n for n in knames), "套件排除遥测")

    # ARM 套件：依赖目录为小写 arm（真实产物的坑）
    karm = next(n for n in kits if n.endswith("_ARM.zip"))
    with zipfile.ZipFile(io.BytesIO(fake.kits[karm])) as kz:
        ps_arm = kz.read("Install.ps1").decode("utf-8")
        arm_deps = [n for n in kz.namelist() if n.startswith("Dependencies/")]
    check("Dependencies\\arm\\" in ps_arm, "ARM 脚本指向小写 arm 依赖目录")
    check(all("/arm/" in n for n in arm_deps), "ARM 套件依赖均在 arm 目录")
    calls_after_first = len(fake.upload_calls)

    print("\n场景 2：再次同步（应全部跳过，不重复下载/上传）")
    sync.main()
    check(len(fake.upload_calls) == calls_after_first, "没有重复上传")
    check(len(fake.releases) == 2, "Release 数量不变")

    print("\n场景 3：模拟上次只传了 bundle、缺常规包，本次应补齐")
    r = fake.releases["ado-4827"]
    r["assets"] = [a for a in r["assets"]
                   if not a["name"].endswith(".zip")]
    check(not any(a["name"].endswith(".zip") for a in r["assets"]), "已人为移除全部常规包")
    sync.main()
    names = [a["name"] for a in r["assets"]]
    check(sum(1 for n in names if n.endswith(".zip")) == 4, "4 个常规包被补齐")
    check(sum(1 for n in names if n.endswith(".appxbundle")) == 1, "bundle 未被重复上传")
    check(len(names) == 6, "补齐后仍为 6 个 asset")

    print("\n场景 4：按构建定义过滤（拆两个仓库）")
    from unittest.mock import patch
    sample = [build_payload(4827), build_payload(4826)]  # id10, id5
    with patch.object(sync, "get_json", return_value={"value": sample}):
        sync.AZURE_DEFINITION_ID = "10"
        got = ORIGINAL_ADO_BUILDS()
        check(len(got) == 1 and got[0]["id"] == 4827, "定义10只保留主版构建")
        sync.AZURE_DEFINITION_ID = "5"
        got = ORIGINAL_ADO_BUILDS()
        check(len(got) == 1 and got[0]["id"] == 4826, "定义5只保留轻量版构建")
        sync.AZURE_DEFINITION_ID = ""
        got = ORIGINAL_ADO_BUILDS()
        check(len(got) == 2, "留空不过滤")

    print("\n全部自测通过 ✅")


def test_keepalive():
    """独立验证保活打卡逻辑：有版本必打卡、无版本按周期打卡。"""
    import importlib
    print("\n[保活] keepalive.py 逻辑测试")
    with tempfile.TemporaryDirectory() as d:
        state = Path(d) / "state.json"
        gout = Path(d) / "github_output"

        def run(new_releases, days_since=None):
            gout.write_text("", encoding="utf-8")
            env = {
                "STATE_FILE": str(state),
                "GITHUB_OUTPUT": str(gout),
                "NEW_RELEASES": str(new_releases),
                "HEARTBEAT_DAYS": "7",
            }
            if days_since is not None:
                # 人为把 last_activity 往前挪 N 天，模拟时间流逝
                if state.exists():
                    data = json.loads(state.read_text(encoding="utf-8"))
                    from datetime import datetime, timedelta, timezone
                    t = datetime.now(timezone.utc) - timedelta(days=days_since)
                    data["last_activity"] = t.strftime("%Y-%m-%dT%H:%M:%SZ")
                    state.write_text(json.dumps(data), encoding="utf-8")
            os.environ.update(env)
            importlib.reload(keepalive_mod)
            keepalive_mod.main()
            return "changed=true" in gout.read_text(encoding="utf-8")

        check(run(new_releases=2) is True, "有新版本 → 打卡")
        check(run(new_releases=0, days_since=0) is False, "无新版本且刚打卡 → 跳过")
        check(run(new_releases=0, days_since=8) is True, "无新版本但超过 7 天 → 打卡")
        data = json.loads(state.read_text(encoding="utf-8"))
        check(data.get("syncs_recorded") == 2, "打卡次数累计正确")


def test_snapshot():
    """验证快照清单包含 asset 的 SHA-256，且历史份数受控。"""
    print("\n[保活] 快照清单测试")
    from datetime import datetime, timezone
    with tempfile.TemporaryDirectory() as d:
        snapdir = str(Path(d) / "snapshots")
        env = {"SNAPSHOT_DIR": snapdir, "SNAPSHOT_KEEP": "2"}
        os.environ.update(env)
        importlib.reload(sync)
        # 构造几个假 asset 文件
        assets = []
        for name in ("a.appx", "b.zip"):
            p = Path(d) / name
            p.write_bytes(b"hello-" + name.encode())
            assets.append(p)
        build = {"id": 4826, "buildNumber": "20261210.4826",
                 "triggerInfo": {"ci.sourceSha": "abc", "ci.message": "测试"},
                 "_links": {"web": {"href": "https://example/4826"}}}
        out = sync.write_snapshot(build, assets, "ado-4826")
        check(out is not None and out.exists(), "生成 LATEST.md")
        content = out.read_text(encoding="utf-8")
        check("SHA-256" in content and "a.appx" in content, "清单含文件与校验和列")
        check(len(content.splitlines()) >= 10, "清单内容完整")
        # 多写几份历史，验证只保留 2 份
        for bid in (4820, 4822, 4824):
            sync.write_snapshot({**build, "id": bid}, assets, f"ado-{bid}")
        hist = list((Path(snapdir) / "history").glob("ado-*.md"))
        check(len(hist) == 2, f"历史快照仅保留 2 份（实际 {len(hist)}）")


if __name__ == "__main__":
    # 先 import keepalive 模块，供 reload 使用
    import importlib
    keepalive_mod = importlib.import_module("keepalive")
    main()
    test_keepalive()
    test_snapshot()
    print("\n全部自测（含保活）通过 ✅")
