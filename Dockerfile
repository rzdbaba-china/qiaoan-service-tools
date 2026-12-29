# 侨安服务工具合集（四库查询 / 三类人员证书查询 / 个人全量获取）
# 构建上下文：当前目录
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    PORT=8765 \
    BIND=0.0.0.0 \
    NO_BROWSER=1 \
    DATA_DIR=/data \
    OUT_DIR=/data/证照地址清单 \
    TEMP=/tmp \
    TMPDIR=/tmp \
    OCR_URL=https://ocr.rzdbaba.cc.cd:1000/api/ocr

WORKDIR /app

# chromium：个人全量获取的微信/电子营业执照扫码登录需要无头内核
# apt 走阿里云源（这台服务器访问 deb.debian.org 很慢）
RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
      sed -i 's|http://deb.debian.org|http://mirrors.aliyun.com|g; s|http://security.debian.org|http://mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update \
 && apt-get install -y --no-install-recommends \
      tzdata libglib2.0-0 libgomp1 chromium fonts-noto-cjk \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*

# nodejs：三类人员查询遇到未知站点 JS 挑战变体时，用本机 node 在沙箱中求解取回访问 Cookie
RUN set -eux; \
    apt-get update \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

COPY server.py sikui.py sanlei_service.py index.html ./
COPY hnzwfw_web.py hnzwfw_client.py hnzwfw_cert_tool.py pubkey.txt ./
COPY sanlei ./sanlei

RUN mkdir -p /data/uploads/sikui /data/uploads/sanlei /data/exports/sanlei \
             /data/logs /data/config /data/字体缓存 /data/证照地址清单 /app/logs

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8765/api/health',timeout=4)"

CMD ["python", "server.py"]