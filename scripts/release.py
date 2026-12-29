"""统一的本地/CI 发布准备、校验与 GitHub Release 发布脚本。

用法示例：
  python scripts/release.py prepare --tag v1.3.0 --include-portable
  python scripts/release.py publish --tag v1.3.0 --title "简印 v1.3.0 · OFD 支持与全面优化" --notes-file release/v1.3.0/release-notes.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "houziyu/InvoicePrinter"
NOTICE_FILES = ("README.md", "CHANGELOG.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "requirements.txt", "requirements-dev.txt")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_onefile_notices(exe: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(exe))
    entries = {name.replace("\\", "/") for name in archive.toc}
    required = {"app.ico", "LICENSE", "THIRD_PARTY_NOTICES.md", "licenses/Pillow/LICENSE"}
    missing = required - entries
    if missing:
        raise RuntimeError(f"EXE 缺少必要内置资源：{sorted(missing)}")


def write_notices_to_zip(bundle: zipfile.ZipFile, prefix: str = "") -> None:
    for name in NOTICE_FILES:
        src = ROOT / name
        if src.is_file():
            bundle.write(src, f"{prefix}{name}")
    for path in sorted((ROOT / "licenses").rglob("*")):
        if path.is_file():
            bundle.write(path, f"{prefix}{path.relative_to(ROOT).as_posix()}")


def prepare(tag: str, include_portable: bool = False) -> Path:
    out_dir = ROOT / "release" / tag
    out_dir.mkdir(parents=True, exist_ok=True)
    exe_src = ROOT / "dist" / "InvoicePrinter.exe"
    if not exe_src.is_file():
        raise FileNotFoundError(f"未找到单文件构建产物：{exe_src}，请先运行 build.ps1。")

    verify_onefile_notices(exe_src)

    exe_dst = out_dir / "InvoicePrinter.exe"
    exe_dst.write_bytes(exe_src.read_bytes())

    env_txt = out_dir / "build-environment.txt"
    freeze = subprocess.check_output([sys.executable, "-m", "pip", "freeze"], text=True)
    env_txt.write_text(
        f"Python {platform.python_version()} / {platform.system()} {platform.machine()}\n{freeze}",
        encoding="utf-8",
    )

    artifacts: list[Path] = [exe_dst]

    onefile_zip = out_dir / f"InvoicePrinter-{tag}-windows-x64.zip"
    with zipfile.ZipFile(onefile_zip, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.write(exe_dst, exe_dst.name)
        bundle.write(env_txt, "build-environment.txt")
        write_notices_to_zip(bundle)
    with zipfile.ZipFile(onefile_zip) as bundle:
        assert bundle.testzip() is None
    artifacts.append(onefile_zip)

    portable_dir = ROOT / "dist" / "InvoicePrinter-portable"
    if include_portable and portable_dir.is_dir():
        portable_zip = out_dir / f"InvoicePrinter-{tag}-windows-x64-portable.zip"
        with zipfile.ZipFile(portable_zip, "w", zipfile.ZIP_DEFLATED) as bundle:
            for item in sorted(portable_dir.rglob("*")):
                if item.is_file():
                    rel = item.relative_to(portable_dir).as_posix()
                    bundle.write(item, f"InvoicePrinter/{rel}")
            bundle.write(env_txt, "InvoicePrinter/build-environment.txt")
            write_notices_to_zip(bundle, prefix="InvoicePrinter/")
        with zipfile.ZipFile(portable_zip) as bundle:
            assert bundle.testzip() is None
        artifacts.append(portable_zip)

    checksums = "".join(f"{sha256_file(p)}  {p.name}\n" for p in artifacts)
    (out_dir / "SHA256SUMS.txt").write_text(checksums, encoding="ascii")
    print(f"Prepared release artifacts in {out_dir}:")
    print(checksums, end="")
    return out_dir


def _get_github_token() -> str:
    env_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if env_token:
        return env_token.strip()
    cred = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        text=True,
        capture_output=True,
        check=True,
        cwd=ROOT,
    )
    fields = dict(line.split("=", 1) for line in cred.stdout.splitlines() if "=" in line)
    token = fields.get("password", "").strip()
    if not token:
        raise RuntimeError("无法获取 GitHub 凭据。")
    return token


def _github_api(token: str, url: str, method: str = "GET", payload=None, content_type: str | None = None):
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname not in {"api.github.com", "uploads.github.com"}:
        raise ValueError(f"Refusing request to unexpected host: {parsed.hostname}")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "InvoicePrinter-release",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        content_type = "application/json"
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=payload, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=300) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and method == "GET":
            return None
        try:
            details = json.loads(exc.read()).get("message", str(exc.code))
        except Exception:
            details = str(exc.code)
        raise RuntimeError(f"GitHub API {method} {parsed.path} failed ({exc.code}): {details}") from None


def publish(tag: str, title: str, notes_file: Path, repo: str = REPO) -> None:
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
    if status:
        raise RuntimeError("请先提交全部源码修改后再发布 Release。")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    tag_commit = subprocess.check_output(["git", "rev-parse", f"{tag}^{{}}"], cwd=ROOT, text=True).strip()
    if tag_commit != commit:
        raise RuntimeError(f"标签 {tag} 指向 {tag_commit}，与当前 HEAD ({commit}) 不一致。")

    folder = ROOT / "release" / tag
    notes = notes_file.read_text(encoding="utf-8")
    candidates = [
        folder / "InvoicePrinter.exe",
        folder / f"InvoicePrinter-{tag}-windows-x64.zip",
        folder / f"InvoicePrinter-{tag}-windows-x64-portable.zip",
        folder / "SHA256SUMS.txt",
    ]
    assets = [p for p in candidates if p.is_file()]
    if not (folder / "InvoicePrinter.exe").is_file() or not (folder / "SHA256SUMS.txt").is_file():
        raise FileNotFoundError(f"{folder} 中缺少 InvoicePrinter.exe 或 SHA256SUMS.txt，请先执行 prepare。")

    token = _get_github_token()
    base = f"https://api.github.com/repos/{repo}"
    release = _github_api(token, f"{base}/releases/tags/{tag}")
    if release is None:
        # 也检查草稿列表中是否已有同 tag 草稿
        all_releases = _github_api(token, f"{base}/releases") or []
        release = next((r for r in all_releases if r.get("tag_name") == tag), None)
    if release is None:
        release = _github_api(
            token,
            f"{base}/releases",
            "POST",
            {
                "tag_name": tag,
                "target_commitish": commit,
                "name": title,
                "body": notes,
                "draft": True,
                "prerelease": False,
            },
        )
        print(f"Created draft release {release['id']} for {tag}", flush=True)
    else:
        if not release.get("draft"):
            raise RuntimeError(f"Release {tag} 已经公开发布，为避免覆盖已发布版本已停止。")
        print(f"Using existing draft release {release['id']} for {tag}", flush=True)

    upload_base = release["upload_url"].split("{", 1)[0]
    for path in assets:
        data = path.read_bytes()
        expected_digest = "sha256:" + hashlib.sha256(data).hexdigest()
        existing = next((a for a in release.get("assets", []) if a["name"] == path.name), None)
        if existing is None:
            url = f"{upload_base}?name={urllib.parse.quote(path.name)}"
            content_type = "text/plain" if path.suffix == ".txt" else ("application/zip" if path.suffix == ".zip" else "application/octet-stream")
            print(f"Uploading {path.name} ({len(data):,} bytes)...", flush=True)
            existing = _github_api(token, url, "POST", data, content_type)
        if existing["size"] != len(data):
            raise RuntimeError(f"Asset size mismatch for {path.name}")
        digest = existing.get("digest")
        if digest and digest != expected_digest:
            raise RuntimeError(f"Asset digest mismatch for {path.name}")
        print(f"Verified {path.name}: {digest or expected_digest}", flush=True)

    published = _github_api(
        token,
        f"{base}/releases/{release['id']}",
        "PATCH",
        {"name": title, "body": notes, "draft": False, "prerelease": False, "make_latest": "true"},
    )
    verified = _github_api(token, f"{base}/releases/{published['id']}")
    assert not verified["draft"] and not verified["prerelease"]
    assert {p.name for p in assets}.issubset({a["name"] for a in verified["assets"]})
    print(
        json.dumps(
            {
                "url": verified["html_url"],
                "tag": verified["tag_name"],
                "commit": commit,
                "assets": [
                    {
                        "name": a["name"],
                        "size": a["size"],
                        "url": a["browser_download_url"],
                    }
                    for a in verified["assets"]
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="InvoicePrinter release packaging and publishing helper")
    sub = parser.add_subparsers(dest="command", required=True)

    prep = sub.add_parser("prepare", help="Verify EXE and package release ZIPs + SHA256SUMS.txt")
    prep.add_argument("--tag", required=True, help="Release tag, e.g. v1.3.0")
    prep.add_argument("--include-portable", action="store_true", help="Also package dist/InvoicePrinter-portable")

    pub = sub.add_parser("publish", help="Upload prepared release assets and publish GitHub Release")
    pub.add_argument("--tag", required=True, help="Release tag, e.g. v1.3.0")
    pub.add_argument("--title", required=True, help="Release title")
    pub.add_argument("--notes-file", required=True, type=Path, help="Markdown file with release notes")
    pub.add_argument("--repo", default=REPO, help="GitHub repo owner/name")

    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.tag, include_portable=args.include_portable)
    elif args.command == "publish":
        publish(args.tag, args.title, args.notes_file, repo=args.repo)


if __name__ == "__main__":
    main()
