#!/usr/bin/env python3
"""Post-release desktop and mobile read-only browser check via a short-lived login_token."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = Path("/home/lin/a-share-research-data")
DEFAULT_PLAYWRIGHT = Path("/usr/lib/node_modules/@playwright/mcp/node_modules/playwright")
DEFAULT_CHROMIUM = Path("/home/lin/.local/bin/chromium")

RUNNER_JS = r"""
const { chromium } = require(process.env.PW_PATH);

async function main() {
  const baseUrl = process.env.BASE_URL;
  const statePath = process.env.STATE_FILE;
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH,
    headless: true,
  });

  const viewports = [
    { name: 'desktop', width: 1440, height: 900 },
    { name: 'mobile', width: 390, height: 844 },
  ];
  const basePaths = ['/', '/research', '/research-library', '/batches', '/policy', '/connections', '/account/nav', '/usage'];
  const results = [];
  let extraBatchPath = null;
  let extraReportPath = null;

  try {
    for (const vp of viewports) {
      const context = await browser.newContext({
        storageState: statePath,
        viewport: { width: vp.width, height: vp.height },
      });
      try {
        const page = await context.newPage();
        const consoleErrors = [];
        const pageErrors = [];
        page.on('console', (msg) => {
          if (msg.type() === 'error') consoleErrors.push(msg.type());
        });
        page.on('pageerror', () => pageErrors.push('pageerror'));

        const paths = [...basePaths];
        for (let i = 0; i < paths.length; i++) {
          const p = paths[i];
          const cStart = consoleErrors.length;
          const pStart = pageErrors.length;
          const resp = await page.goto(baseUrl + p, { waitUntil: 'networkidle', timeout: 25000 });
          const status = resp ? resp.status() : 0;
          const overflow = await page.evaluate(() => {
            const doc = document.documentElement;
            return Math.max(0, doc.scrollWidth - doc.clientWidth);
          });
          if (p === '/batches' && !extraBatchPath) {
            extraBatchPath = await page.evaluate(() => {
              const a = Array.from(document.querySelectorAll('a[href]')).find(
                (el) => /^\/batches\/\d+$/.test(el.getAttribute('href') || ''),
              );
              return a ? a.getAttribute('href') : null;
            });
            if (extraBatchPath) paths.push(extraBatchPath);
          }
          if (p === '/research-library' && !extraReportPath) {
            extraReportPath = await page.evaluate(() => {
              const a = Array.from(document.querySelectorAll('a[href]')).find(
                (el) => /^\/reports\/\d+$/.test(el.getAttribute('href') || ''),
              );
              return a ? a.getAttribute('href') : null;
            });
            if (extraReportPath) paths.push(extraReportPath);
          }
          results.push({
            path: p,
            viewport: vp.name,
            status,
            console_errors: consoleErrors.length - cStart,
            page_errors: pageErrors.length - pStart,
            overflow_px: overflow,
          });
        }
        if (vp.name !== 'desktop') {
          for (const extra of [extraBatchPath, extraReportPath]) {
            if (extra && !paths.includes(extra)) {
              const cStart = consoleErrors.length;
              const pStart = pageErrors.length;
              const resp = await page.goto(baseUrl + extra, { waitUntil: 'networkidle', timeout: 25000 });
              const status = resp ? resp.status() : 0;
              const overflow = await page.evaluate(() => {
                const doc = document.documentElement;
                return Math.max(0, doc.scrollWidth - doc.clientWidth);
              });
              results.push({
                path: extra,
                viewport: vp.name,
                status,
                console_errors: consoleErrors.length - cStart,
                page_errors: pageErrors.length - pStart,
                overflow_px: overflow,
              });
            }
          }
        }
      } finally {
        await context.close();
      }
    }
  } finally {
    await browser.close();
  }

  const ok = results.every((r) => r.status === 200 && r.console_errors === 0 && r.page_errors === 0 && r.overflow_px === 0);
  console.log(JSON.stringify({ ok, base_url: baseUrl, results }));
  if (!ok) process.exit(1);
}

main().catch((err) => {
  console.error(err && err.message ? err.message : String(err));
  process.exit(1);
});
"""


def _resolve_base_url(cli_value: str | None) -> str:
    raw = cli_value or os.environ.get("PUBLIC_BASE_URL", "")
    if not raw:
        env_file = ROOT / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if line.startswith("PUBLIC_BASE_URL="):
                    raw = line.split("=", 1)[1].strip().strip("'\"")
                    break
    raw = raw.rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"PUBLIC_BASE_URL 无效或未配置：{raw!r}")
    return raw


def run_check(
    *,
    data_dir: Path,
    base_url: str,
    minutes: int,
    playwright_path: Path,
    chromium_path: Path,
) -> int:
    if not data_dir.is_dir():
        raise ValueError(f"DATA_DIR 不存在：{data_dir}")
    if not 1 <= minutes <= 15:
        raise ValueError("minutes 须在 1–15 之间")
    if not playwright_path.exists():
        raise ValueError(f"Playwright 路径不存在：{playwright_path}")
    if not chromium_path.is_file():
        raise ValueError(f"Chromium 可执行文件不存在：{chromium_path}")

    state_dir = Path(tempfile.mkdtemp(prefix="ashare-readonly-"))
    os.chmod(state_dir, 0o700)
    state_file = state_dir / "state.json"
    token_env = os.environ | {"DATA_DIR": str(data_dir), "PUBLIC_BASE_URL": base_url}

    try:
        subprocess.run(
            [sys.executable, "-m", "a_share_research.login_token",
             "--minutes", str(minutes), "--storage-state", str(state_file)],
            cwd=ROOT, env=token_env, check=True, stdout=subprocess.DEVNULL,
        )
        node_env = os.environ | {
            "STATE_FILE": str(state_file),
            "BASE_URL": base_url,
            "PW_PATH": str(playwright_path),
            "CHROMIUM_PATH": str(chromium_path),
        }
        proc = subprocess.run(["node", "-e", RUNNER_JS], cwd=ROOT, env=node_env, check=False)
        return proc.returncode
    finally:
        if state_file.is_file():
            try:
                subprocess.run(
                    [sys.executable, "-m", "a_share_research.login_token",
                     "revoke", "--storage-state", str(state_file)],
                    cwd=ROOT, env=token_env, check=True, stdout=subprocess.DEVNULL,
                )
            except subprocess.CalledProcessError as exc:
                print(f"只读会话吊销失败：{exc}", file=sys.stderr)
        shutil.rmtree(state_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DATA_DIR") or DEFAULT_DATA_DIR))
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--minutes", type=int, default=15)
    parser.add_argument("--playwright", type=Path, default=DEFAULT_PLAYWRIGHT)
    parser.add_argument("--chromium", type=Path, default=DEFAULT_CHROMIUM)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        base_url = _resolve_base_url(args.base_url)
        return run_check(
            data_dir=args.data_dir,
            base_url=base_url,
            minutes=args.minutes,
            playwright_path=args.playwright,
            chromium_path=args.chromium,
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
