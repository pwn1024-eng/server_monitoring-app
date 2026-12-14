# Live Server Monitor

A small self-hosted dashboard for HTTP/HTTPS availability and TCP port checks. It stores monitor configuration and 7 days of check history in SQLite.

## Run with Docker Compose

```bash
cd live-server-monitor
docker compose up -d --build
```

Open locally on the Ubuntu host: `http://127.0.0.1:8090`. From another device on
the same LAN, open `http://<host-lan-ip>:8090` (for example,
`http://192.168.0.12:8090`).

The dashboard has no user authentication. This port mapping makes it available
on the host's network interfaces, so restrict access with your network/firewall
and do not expose it directly to the public internet. For access outside your
LAN, use a VPN or an authenticated reverse proxy.

## Add monitors

- HTTP/HTTPS: `https://your-domain.example` or a reachable internal URL
- TCP: `your-hostname:443`, `10.0.0.5:22`, or `[IPv6]:port`

The monitor container must be able to route to the targets. Docker's default network can reach public addresses and the host as configured, but internal LAN routes/firewall rules may need adjustment.

## Configuration

Edit `docker-compose.yml` environment values:

- `CHECK_INTERVAL_SECONDS`: minimum 10 seconds; default 30
- `REQUEST_TIMEOUT_SECONDS`: default 5
- `DATABASE_PATH`: default `/data/monitor.db`

## API

- `GET /api/health`
- `GET /api/monitors`
- `POST /api/monitors` JSON `{ "name": "Web", "target": "https://example.com", "kind": "http" }`
- `DELETE /api/monitors/{id}`
- `GET /api/monitors/{id}/history`

## Notes

- A successful HTTP response below 500 is marked UP; 5xx is DEGRADED.
- TCP checks indicate that a port accepts a connection; they do not validate application health.
- This starter does not yet include email notifications, login, TLS termination, or resource metrics (CPU/RAM/disk). Add authentication before any shared or internet-facing deployment.
