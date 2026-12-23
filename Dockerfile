# Image with the service, the pusher and gh. See docs/install-guide.md, Run the service as a container.
FROM python:3.12-slim-trixie
RUN apt-get update \
 && apt-get install -y --no-install-recommends gh ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY watchwire_mcp ./watchwire_mcp
COPY pusher ./pusher
RUN pip install --no-cache-dir .
USER 1000:1000
CMD ["python", "-m", "watchwire_mcp.server"]
