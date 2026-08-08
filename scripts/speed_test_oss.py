#!/usr/bin/env python3
"""OSS 下载测速脚本（真实读 body，单连接 + 并发两档）。

复制到目标机器直接执行（python3 即可，无其他仓库依赖）：

    python3 speed_test_oss.py
    # 可选参数（默认值见下）
    python3 speed_test_oss.py --prefix maas-api-llm/chat-api-log/20260804/ --objects 30 --concurrency 16

依赖：pip install tos   （未安装时脚本会提示）
凭据：环境变量 TOS_AK/TOS_SK，或命令行 --ak/--sk
端点：外网默认 tos-cn-shanghai.volces.com；火山内网机器可 --endpoint tos-cn-shanghai.ivolces.com
"""
import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor


def parse():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ak", default=os.getenv("TOS_AK", ""))
    p.add_argument("--sk", default=os.getenv("TOS_SK", ""))
    p.add_argument("--endpoint", default=os.getenv("TOS_ENDPOINT", "tos-cn-shanghai.volces.com"))
    p.add_argument("--bucket", default=os.getenv("TOS_BUCKET", "prod-chat-api-log"))
    p.add_argument("--prefix", default=os.getenv("TOS_PREFIX", "maas-api-llm/chat-api-log/20260804/"))
    p.add_argument("--objects", type=int, default=int(os.getenv("TOS_MAX", "30")))
    p.add_argument("--concurrency", type=int, default=int(os.getenv("TOS_CONC", "16")))
    return p.parse_args()


def _read_all(resp):
    n = 0
    while True:
        chunk = resp.read(1 << 16)
        if not chunk:
            break
        n += len(chunk)
    close = getattr(resp, "close", None)
    if close:
        close()
    return n


def _load_credentials(args):
    """凭据优先级：命令行 > 环境变量 > ~/.oss_loader/config。"""
    ak, sk = args.ak, args.sk
    if not (ak and sk):
        import json
        try:
            cfg = json.loads(open(os.path.expanduser("~/.oss_loader/config"), encoding="utf-8").read())
            ak, sk = ak or cfg.get("ak", ""), sk or cfg.get("sk", "")
        except (OSError, ValueError):
            pass
    return ak, sk


def main():
    args = parse()
    args.ak, args.sk = _load_credentials(args)
    if not (args.ak and args.sk):
        print("错误：请设置 TOS_AK/TOS_SK 环境变量、--ak/--sk 参数，或 ~/.oss_loader/config")
        sys.exit(1)
    try:
        import tos
    except ImportError:
        print("缺少依赖：pip install tos")
        sys.exit(1)

    client = tos.TosClientV2(
        ak=args.ak, sk=args.sk, endpoint=args.endpoint,
        region="cn-shanghai", socket_timeout=300, max_retry_count=3,
    )

    # 1. 列举对象
    objects = []
    token = None
    while True:
        params = dict(bucket=args.bucket, prefix=args.prefix, max_keys=1000)
        if token:
            params["continuation_token"] = token
        resp = client.list_objects_type2(**params)
        objects.extend(resp.contents)
        if not resp.is_truncated or len(objects) >= args.objects:
            break
        token = resp.next_continuation_token
    objects = objects[:args.objects]
    if not objects:
        print(f"前缀下无对象：{args.prefix}")
        sys.exit(1)
    total_bytes = sum(o.size for o in objects)
    print(f"对象 {len(objects)} 个，共 {total_bytes / 2**20:.1f} MB；端点 {args.endpoint}")

    # 2. 单连接测速（真实读 body）
    o = objects[len(objects) // 2]
    t0 = time.time()
    n = _read_all(client.get_object(args.bucket, o.key))
    dt = time.time() - t0
    single = n / dt / 2**20
    print(f"单连接：{n / 2**20:.1f} MB / {dt:.1f}s = {single:.2f} MB/s ({single * 8:.1f} Mbps)")

    # 3. 并发测速（模拟实际下载模式）
    def fetch(o):
        t0 = time.time()
        n = _read_all(client.get_object(args.bucket, o.key))
        return n, time.time() - t0

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(fetch, objects))
    dt = time.time() - t0
    total = sum(n for n, _ in results)
    speed = total / dt / 2**20
    print(f"并发 {args.concurrency}：{total / 2**20:.1f} MB / {dt:.1f}s = {speed:.2f} MB/s ({speed * 8:.1f} Mbps)")
    print(f"每日 27GB 数据下载估算：{27 * 1024 / speed / 60:.0f} 分钟")


if __name__ == "__main__":
    main()
