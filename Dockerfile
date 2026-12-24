FROM python:3.12-slim AS build
WORKDIR /app
RUN pip install --no-cache-dir uv==0.13.7
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable --no-cache --python /usr/local/bin/python

FROM python:3.12-slim
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN mkdir /data && chown 1000:1000 /data
WORKDIR /data
USER 1000:1000
ENTRYPOINT ["gacha-sign"]
CMD ["serve"]
