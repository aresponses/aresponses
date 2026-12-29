# Base image for running other projects' test suites. Only this file and the
# in-container scripts are ours; the projects are treated as hostile.
ARG PY=3.13
FROM python:${PY}
RUN pip install --no-cache-dir uv poetry && useradd -m runner
COPY in-container /home/runner/harness
USER runner
WORKDIR /home/runner
ENV UV_LINK_MODE=copy PYTHONDONTWRITEBYTECODE=1
