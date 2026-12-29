# -*- coding: utf-8 -*-
"""
部署「侨安服务工具合集」到 Debian 服务器（192.168.50.138，SSH 入口 rzdbaba.cc.cd:1020）

用法（在本机执行）：
    python deploy.py                 # 上传源码 + 服务器上构建镜像 + 启动容器 + 健康检查
    python deploy.py --no-build      # 只上传并重启（不重新构建镜像）

环境变量可覆盖：
    SSH_HOST（默认 rzdbaba.cc.cd） SSH_PORT（默认 1020） SSH_USER（默认 root）
    SSH_PASS（必须通过环境变量提供；未提供时在终端交互输入，不写入源码）
    REMOTE_DIR（默认 /docker/qiaoan-query-tools）
"""
import getpass
import io
import os
import sys
import tarfile
import time
import argparse

import paramiko

HERE = os.path.dirname(os.path.abspath(__file__))
SSH_HOST = os.environ.get("SSH_HOST", "rzdbaba.cc.cd")
SSH_PORT = int(os.environ.get("SSH_PORT", "1020"))
SSH_USER = os.environ.get("SSH_USER", "root")
SSH_PASS = os.environ.get("SSH_PASS") or getpass.getpass("SSH password for %s@%s: " % (SSH_USER, SSH_HOST))
REMOTE_DIR = os.environ.get("REMOTE_DIR", "/docker/qiaoan-query-tools")
BASE_IMAGE = "python:3.12-slim"
BASE_IMAGE_MIRRORS = [
    "docker.m.daocloud.io/library/python:3.12-slim",
    "docker.1ms.run/library/python:3.12-slim",
]

EXCLUDE_DIRS = {"data", "__pycache__", ".git", ".idea", ".vscode", "logs"}
EXCLUDE_FILES = {"deploy.py", ".DS_Store"}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".log")


def pack_project(out_path):
    count = 0
    with tarfile.open(out_path, "w:gz") as tf:
        for name in sorted(os.listdir(HERE)):
            if name in EXCLUDE_DIRS or name in EXCLUDE_FILES:
                continue
            full = os.path.join(HERE, name)
            if os.path.isdir(full):
                for root, dirs, files in os.walk(full):
                    dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
                    for fn in sorted(files):
                        if fn in EXCLUDE_FILES or fn.endswith(EXCLUDE_SUFFIX):
                            continue
                        fp = os.path.join(root, fn)
                        rel = os.path.relpath(fp, HERE).replace("\\", "/")
                        tf.add(fp, arcname=rel)
                        count += 1
            else:
                if name.endswith(EXCLUDE_SUFFIX):
                    continue
                tf.add(full, arcname=name)
                count += 1
    return count


def run(ssh, cmd, timeout=1800, echo=True):
    if echo:
        print(">>>", cmd, flush=True)
    chan = ssh.get_transport().open_session()
    chan.settimeout(timeout)
    chan.exec_command(cmd)
    out = b""
    err = b""
    while True:
        if chan.recv_ready():
            data = chan.recv(65536)
            out += data
            if echo:
                sys.stdout.write(data.decode("utf-8", "replace"))
                sys.stdout.flush()
        if chan.recv_stderr_ready():
            data = chan.recv_stderr(65536)
            err += data
            if echo:
                sys.stderr.write(data.decode("utf-8", "replace"))
                sys.stderr.flush()
        if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
            break
        time.sleep(0.05)
    rc = chan.recv_exit_status()
    return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-build", action="store_true", help="不重新构建镜像，直接 up -d")
    args = ap.parse_args()

    tar_path = os.path.join(os.environ.get("TEMP", "/tmp"), "qiaoan_query_tools.tar.gz")
    n = pack_project(tar_path)
    print("打包 %d 个文件：%s（%.1f KB）" % (n, tar_path, os.path.getsize(tar_path) / 1024.0))

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    print("连接 %s:%d ..." % (SSH_HOST, SSH_PORT))
    ssh.connect(SSH_HOST, port=SSH_PORT, username=SSH_USER, password=SSH_PASS,
                timeout=20, banner_timeout=20, auth_timeout=20)

    # 0) 检查端口占用
    rc, out, _ = run(ssh, "ss -lntp | grep ':8691 ' || true", echo=False)
    if out.strip():
        print("注意：宿主机 8691 端口当前有监听：\n" + out.strip())

    # 1) 上传
    run(ssh, "mkdir -p " + REMOTE_DIR, echo=False)
    sftp = ssh.open_sftp()
    remote_tar = "/tmp/qiaoan_query_tools.tar.gz"
    sftp.put(tar_path, remote_tar)
    sftp.close()
    rc, out, err = run(ssh, "tar -xzf %s -C %s && rm -f %s && ls -la %s" % (remote_tar, REMOTE_DIR, remote_tar, REMOTE_DIR))
    if rc != 0:
        print("解压失败：", err)
        sys.exit(1)

    # 2) 基础镜像：本地没有就优先走镜像源拉取再 tag，避免 Docker Hub 直连慢
    if not args.no_build:
        rc, has, _ = run(ssh, "docker image inspect %s >/dev/null 2>&1 && echo yes || echo no" % BASE_IMAGE, echo=False)
        if has.strip() != "yes":
            pulled = False
            for src in BASE_IMAGE_MIRRORS:
                rc, _, err = run(ssh, "docker pull %s" % src, timeout=600, echo=True)
                if rc == 0:
                    run(ssh, "docker tag %s %s" % (src, BASE_IMAGE), echo=False)
                    pulled = True
                    break
            if not pulled:
                rc, _, err = run(ssh, "docker pull %s" % BASE_IMAGE, timeout=600, echo=True)
                if rc != 0:
                    print("拉取基础镜像失败：", err)
                    sys.exit(1)

    # 3) 构建并启动
    if args.no_build:
        up_cmd = "cd %s && docker compose up -d --force-recreate" % REMOTE_DIR
    else:
        up_cmd = "cd %s && docker compose up -d --build" % REMOTE_DIR
    rc, out, err = run(ssh, up_cmd, timeout=2400)
    if rc != 0:
        print("docker compose 失败：\n", err[-2000:])
        sys.exit(1)

    # 4) 健康检查与信息输出
    time.sleep(3)
    run(ssh, "docker ps --filter name=qiaoan-query-tools --format '{{.Names}} {{.Status}} {{.Ports}}'")
    rc, out, err = run(ssh, "docker logs --tail 20 qiaoan-query-tools", echo=False)
    print("---- 容器最近日志 ----\n" + out.strip())
    rc, out, err = run(ssh, "curl -sS -m 8 http://127.0.0.1:8691/api/health", echo=False)
    print("---- 健康检查 ----\n" + out.strip())
    rc, out, err = run(ssh, "curl -sS -m 8 http://127.0.0.1:8691/ | grep -o '<title>[^<]*</title>'", echo=False)
    print("---- 首页标题 ----\n" + out.strip())
    run(ssh, "ls -la %s/data/logs" % REMOTE_DIR)
    ssh.close()
    print("完成：http://192.168.50.138:8691")


if __name__ == "__main__":
    main()