#!/usr/bin/env python3
"""用本地 AWS CLI 在新加坡 Lightsail 查找 3.0.*.* 静态 IPv4。"""

import argparse
import ipaddress
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid


REGION = "ap-southeast-1"
TARGET = ipaddress.IPv4Network("3.0.0.0/16")
REQUEST_GAP = 10
# 每轮通常包含申请和释放，两个操作都计入每小时的修改额度。
ALLOCATION_GAP = 180
ACTIVE_SECONDS = 60 * 60
PAUSE_SECONDS = 30 * 60
SUCCESS_STATES = {"Succeeded", "Completed"}


class AwsError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class Lightsail:
    def __init__(self, profile):
        self.command = ["aws", "lightsail", "--region", REGION]
        if profile:
            self.command.extend(["--profile", profile])
        # 关闭 CLI 的自动重试，让每条 Lightsail 请求都经过相同的节流。
        self.env = {**os.environ, "AWS_MAX_ATTEMPTS": "1", "AWS_CLI_ERROR_FORMAT": "legacy"}
        self.next_request_at = 0
        self.last_allocation_at = 0

    def call(self, action, *arguments):
        time.sleep(max(0, self.next_request_at - time.monotonic()))
        try:
            result = subprocess.run(
                [*self.command, action, *arguments, "--output", "json",
                 "--no-cli-pager", "--no-cli-auto-prompt",
                 "--cli-connect-timeout", "10", "--cli-read-timeout", "20"],
                capture_output=True,
                text=True,
                env=self.env,
                timeout=60,
                # 终端中断交给父进程处理，已发出的修改请求可以正常返回。
                start_new_session=True,
            )
        except subprocess.TimeoutExpired as exc:
            raise AwsError(f"{action} 等待 AWS CLI 超时") from exc
        finally:
            finished_at = time.monotonic()
            self.next_request_at = finished_at + REQUEST_GAP
            if action == "allocate-static-ip":
                self.last_allocation_at = finished_at
        if result.returncode:
            detail = result.stderr.strip() or f"AWS CLI 退出码 {result.returncode}"
            match = re.search(r"An error occurred \(([^)]+)\)", detail)
            raise AwsError(f"{action} 失败：{detail}", match[1] if match else None)
        try:
            payload = json.loads(result.stdout)
        except ValueError as exc:
            raise AwsError(f"{action} 返回了无效的 JSON") from exc
        if not isinstance(payload, dict):
            raise AwsError(f"{action} 返回了无效的 JSON 对象")
        return payload

    def change(self, action, name):
        operations = self.call(action, "--static-ip-name", name).get("operations", [])
        if not isinstance(operations, list) or not operations:
            raise AwsError(f"{action} 未返回操作状态")
        operation = operations[0]
        try:
            for _ in range(3):
                if operation["status"] not in {"NotStarted", "Started"}:
                    break
                operation = self.call("get-operation", "--operation-id", operation["id"])["operation"]
            status = operation["status"]
        except (KeyError, TypeError) as exc:
            raise AwsError(f"{action} 返回了无效的操作状态") from exc
        if status not in SUCCESS_STATES:
            detail = operation.get("errorDetails") or status
            raise AwsError(f"{action} 未成功完成：{detail}")

    def address(self, name):
        for attempt in range(3):
            try:
                response = self.call("get-static-ip", "--static-ip-name", name)
                return ipaddress.IPv4Address(response["staticIp"]["ipAddress"])
            except AwsError as exc:
                if exc.code != "NotFoundException" or attempt == 2:
                    raise
            except (KeyError, TypeError, ValueError) as exc:
                raise AwsError("get-static-ip 返回了无效的 IPv4 地址") from exc

    def show_recovery(self, name):
        release = [*self.command, "release-static-ip", "--static-ip-name", name]
        print(f"如需核查或释放可能残留的资源 {name}，请先在 Lightsail 控制台确认。", file=sys.stderr)
        print(f"手动释放命令：{shlex.join(release)}", file=sys.stderr)


def wait_until(deadline, should_stop):
    while not should_stop():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(remaining, 1))
    return False


def search(aws, attempts, should_stop, *, active_until=None):
    if active_until is None:
        active_until = time.monotonic() + ACTIVE_SECONDS
    attempt = 0
    while attempts is None or attempt < attempts:
        now = time.monotonic()
        allocation_ready = aws.last_allocation_at + ALLOCATION_GAP if attempt else now
        ready_at = max(allocation_ready, aws.next_request_at)
        if now < ready_at < active_until:
            print(f"等待 {ready_at - now:.0f} 秒后再申请。", file=sys.stderr, flush=True)
        if not wait_until(min(ready_at, active_until), should_stop):
            break
        if time.monotonic() >= active_until:
            # 已发出的申请和相应清理均已结束，暂停时间从这里开始计算。
            pause_until = time.monotonic() + PAUSE_SECONDS
            print("运行满 1 小时，暂停 30 分钟。", file=sys.stderr, flush=True)
            if not wait_until(pause_until, should_stop):
                break
            print("暂停结束，继续查找。", file=sys.stderr, flush=True)
            active_until = time.monotonic() + ACTIVE_SECONDS
            continue
        attempt += 1
        name = f"ip30-{uuid.uuid4().hex[:10]}"
        progress = str(attempt) if attempts is None else f"{attempt}/{attempts}"
        print(f"[{progress}] 申请 {name}", file=sys.stderr, flush=True)
        try:
            aws.change("allocate-static-ip", name)
        except AwsError:
            # 分配结果不明时保留唯一名称供核查，停止发起新的修改请求。
            aws.show_recovery(name)
            raise
        keep = False
        try:
            if should_stop():
                break
            address = aws.address(name)
            keep = address in TARGET and not should_stop()
            if keep:
                print(f"命中 {address}，已保留 {name}（{REGION}）。")
                return 0
            print(f"释放 {name}（{address}）。", file=sys.stderr, flush=True)
        finally:
            if not keep:
                try:
                    aws.change("release-static-ip", name)
                except AwsError:
                    aws.show_recovery(name)
                    raise
    if should_stop():
        print("已停止搜索。", file=sys.stderr)
        return 130
    print(f"尝试 {attempt} 次，未分配到 {TARGET} 内的地址。", file=sys.stderr)
    return 1


def main(*, active_until=None):
    parser = argparse.ArgumentParser(
        description=f"在 Lightsail 新加坡区（{REGION}）申请静态 IP，保留首个 3.0.*.*。",
        epilog=(
            f"所有 AWS 请求（含释放）间隔至少 {REQUEST_GAP} 秒，两次申请间隔至少 {ALLOCATION_GAP} 秒。"
            "每运行 1 小时暂停 30 分钟，然后继续查找。"
        ),
    )
    parser.add_argument("--profile", help="本地 AWS CLI 配置名，默认使用当前凭证")
    parser.add_argument("--attempts", type=int, help="全程最多申请次数，省略时按周期持续查找")
    args = parser.parse_args()
    if args.attempts is not None and args.attempts < 1:
        parser.error("--attempts 必须大于 0")

    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        return search(Lightsail(args.profile), args.attempts, lambda: stopping, active_until=active_until)
    except FileNotFoundError:
        print("找不到 aws，请安装 AWS CLI 并确保它位于 PATH。", file=sys.stderr)
    except AwsError as exc:
        print(exc, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
