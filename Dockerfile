ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG UV_VERSION=0.13.0
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:${PATH}"
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" "uv==${UV_VERSION}"
COPY pyproject.toml uv.lock /app/
RUN uv sync --locked --no-dev --no-cache
COPY ez_pull.py /app/ez_pull.py
COPY ez_pull /app/ez_pull
RUN useradd --create-home --uid 10001 ezpull \
    && mkdir -p /var/lib/ez-pull \
    && chown -R ezpull:ezpull /app /var/lib/ez-pull
USER ezpull
ENTRYPOINT ["python", "/app/ez_pull.py"]
