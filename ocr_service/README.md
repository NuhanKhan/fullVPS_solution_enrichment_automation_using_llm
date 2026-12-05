# Local OCR service (PaddleOCR-VL)

Reads a scanned PDF with PaddleOCR-VL on our own GPU server and returns its page text over HTTP.
The pipeline calls `POST /ocr`; `GET /health` says whether every worker has finished starting.

The service is a separate program with its own Python 3.10 environment (`/opt/ocr/paddle`), because
Paddle is not in the app image and cannot run on the app's Python 3.13. The app only needs the HTTP
API and `OCR_BACKEND = "local"` in `enrichment/config.py`.

## Run it by hand

```bash
cd /opt/ocr && source paddle/bin/activate   # the Python 3.10 environment with paddleocr 3.7.0
python -m ocr_service.server --host 172.17.0.1 --port 8200 --workers 3 \
    --vlm-urls http://127.0.0.1:8118/v1,http://127.0.0.1:8119/v1
```

The app runs in Docker and reaches the host through `host.docker.internal`, which resolves to the
host's Docker bridge address (normally `172.17.0.1`; find it with `ip -4 addr show docker0`). A
service bound to `127.0.0.1` is not reachable from a container, so on the GPU server start it with
`--host` set to that bridge address, never `0.0.0.0`. The firewall must allow port 8200 only from
the Docker networks. The default `--host 127.0.0.1` is safe for a test run on the host itself.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--host` | `127.0.0.1` | Address to listen on. Use the Docker bridge address on the GPU server. |
| `--port` | `8200` | Port the app calls. |
| `--workers` | `3` | Worker processes, one pipeline each (about 4 GB of GPU memory each). |
| `--vlm-urls` | the two local vLLM servers | Recognition servers; worker `i` uses `i % count`. |
| `--max-mb` | `100` | Largest PDF accepted, in MB. |
| `--max-waiting` | `64` | Requests served at once; more get `503 busy`. |

Check it:

```bash
curl http://172.17.0.1:8200/health   # the address given to --host
# {"ok": true, "workers": 3}
curl --data-binary @a.pdf -H "Content-Type: application/pdf" http://172.17.0.1:8200/ocr
```

A pipeline takes about a minute to build, so `/health` answers `503` until the workers are ready and
the app exits with an `ocr:` error when it is not. Each worker writes the PDF to a temporary file,
reads it with `predict(..., use_queues=True)`, and removes the file. Image tags and div wrappers are
removed, HTML tables come back as plain lines with the cells of each row joined by ` | `, and a
phrase the model loops 15 or more times is cut to one copy; the page is counted in `looped_pages`
rather than treated as an error.

## Run it as a systemd service

Create `/etc/systemd/system/ocr-service.service` (the senior installs it on the GPU server):

```ini
[Unit]
Description=Local PaddleOCR-VL OCR service
# docker0 must exist before the bridge address can be bound; the two vLLM servers must be up.
After=network.target docker.service ocr-vlm.service ocr-vlm2.service
Wants=docker.service ocr-vlm.service ocr-vlm2.service

[Service]
Type=simple
WorkingDirectory=/opt/ocr
Environment=PATH=/opt/ocr/paddle/bin:/usr/local/bin:/usr/bin:/bin
# Check the real Docker bridge address at deploy (normally 172.17.0.1 with ip -4 addr show docker0).
ExecStart=/opt/ocr/paddle/bin/python -m ocr_service.server --host 172.17.0.1 --port 8200 --workers 3
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ocr-service
sudo systemctl status ocr-service
```

The service listens on the Docker bridge address so the app container can reach it through
`host.docker.internal:host-gateway`, which `docker-compose.yml` already sets for the `app` service.
