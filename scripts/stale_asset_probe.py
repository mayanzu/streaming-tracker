#!/usr/bin/env python3
"""复现「用户手上那份旧字节」，用于区分「修复无效」与「用户没收到修复」。

背景：static/css/style.css?v=<sha> 走 `Cache-Control: public, max-age=31536000, immutable`。
同一个 ?v= URL 一年内浏览器不会再请求 —— 只改文件不 bump ?v=，手机就永远吃旧字节。
本脚本把 HEAD 里那份旧 CSS/JS 喂给页面，其余请求转发到 :8000，用同一个触摸探针
对比「旧字节」与「当前字节」的外层 scrollTop。

用法：
    python3 scripts/stale_asset_probe.py --port 8089
    # 然后浏览器打开 http://127.0.0.1:8089/ 做移动端触摸探针，
    # 对比 http://127.0.0.1:8000/ 的结果。

参数：
    --port       本地代理端口（默认 8089）
    --upstream   真实后端地址（默认 http://127.0.0.1:8000）
    --ref        取旧字节的 git ref（默认 HEAD，即上次发版提交的上一版）
    --asset      要替换的静态资源路径（可重复；默认 css 与 js 两个都替换）
"""

import argparse
import http.server
import socketserver
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DEFAULT_ASSETS = [
    "/static/css/style.css",
    "/static/js/app.js",
]


def _git_show(ref: str, path: str) -> bytes:
    """取指定 git ref 下的文件内容；取不到就报错退出。"""
    result = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=BASE_DIR, capture_output=True,
    )
    if result.returncode != 0:
        sys.exit(
            f"无法从 {ref} 读取 {path}：\n"
            f"{result.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return result.stdout


class Handler(http.server.BaseHTTPRequestHandler):
    """旧字节代理：命中的静态资源用旧版，其余原样转发给 upstream。"""

    protocol_version = "HTTP/1.1"
    upstream = "http://127.0.0.1:8000"
    old_assets: dict = {}
    mime = {
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
    }

    def log_message(self, format, *args):
        """静默：探针输出要干净。"""

    def _send(self, body, ctype, code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # 关掉缓存，否则浏览器会拿自己那份缓存，探针就不准了
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in self.old_assets:
            suffix = Path(path).suffix
            return self._send(
                self.old_assets[path],
                self.mime.get(suffix, "application/octet-stream"),
            )
        try:
            with urllib.request.urlopen(self.upstream + self.path, timeout=60) as resp:
                return self._send(
                    resp.read(),
                    resp.headers.get("Content-Type", "application/octet-stream"),
                    resp.status,
                )
        except urllib.error.HTTPError as exc:
            return self._send(exc.read(), "text/plain", exc.code)
        except Exception as exc:
            return self._send(str(exc), "text/plain", 502)

    do_HEAD = do_GET


def main():
    parser = argparse.ArgumentParser(description="旧字节代理：复现用户手上那份缓存")
    parser.add_argument("--port", type=int, default=8089)
    parser.add_argument("--upstream", default="http://127.0.0.1:8000")
    parser.add_argument("--ref", default="HEAD",
                        help="取旧字节的 git ref（默认 HEAD）")
    parser.add_argument("--asset", action="append", default=None,
                        help="要替换的静态资源路径，可重复")
    args = parser.parse_args()

    assets = args.asset or DEFAULT_ASSETS
    Handler.upstream = args.upstream
    for path in assets:
        repo_path = path.lstrip("/")
        Handler.old_assets[path] = _git_show(args.ref, repo_path)

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("127.0.0.1", args.port), Handler) as httpd:
        print(f"旧字节代理已启动：http://127.0.0.1:{args.port}/  "
              f"(旧字节来自 {args.ref}，其余转发 {args.upstream})", flush=True)
        print("替换的资源：" + "、".join(assets), flush=True)
        print("Ctrl-C 结束。", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止。", flush=True)


if __name__ == "__main__":
    main()
