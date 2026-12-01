# SmartCity-TrafficMonitor

A BME traffic monitoring project. Each camera worker uses YOLO and ByteTrack to
count vehicles. The dashboard shows the selected camera's live video, minute
counts, and forecasts.

## Start the dashboard

If you don't have an `.env` file, copy `.env.example` to `.env`. Set the first
camera's YouTube, HTTP, or RTSP URL as `TRAFFIC_SOURCE_CAM1`.

To enable the second camera, set these lines in `.env` and choose **cam2** in
the dashboard dropdown after startup.

```dotenv
TRAFFIC_SOURCE_CAM2='xyz'
COMPOSE_PROFILES=cam2
```

```sh
sudo docker compose up -d --build
```

Open the [local dashboard](http://127.0.0.1:8001/dashboard). Both streams use
port `8001`. Omit `sudo` if your account already has Docker access.

## Open over Tailscale

Sign both devices into the same tailnet and leave `TRAFFIC_BIND_IP=127.0.0.1`
in `.env`. On the Docker host, run:

```sh
sudo tailscale serve --bg 8001
tailscale serve status
```

Open the HTTPS address it prints and append `/dashboard`. Both cameras use
the same address. If you set up the old `/camera/` route, remove it with
`sudo tailscale serve --bg --set-path=/camera/ 8002 off`.

If the page returns **502**, check the dashboard's startup logs:

```sh
sudo docker compose ps -a dashboard
sudo docker compose logs --tail=80 dashboard
```

## Stop or reset

`sudo docker compose down` stops the stack and keeps traffic history. All
cameras share `traffic-multicam.db` in the project's `traffic-data` volume.

To start from empty, or if startup reports a legacy database, reset the volume
once. **This deletes all traffic history in the project volume.**

```sh
sudo docker compose down --volumes &&
sudo docker compose up -d --no-build
```

Later starts reuse the new database.

## Development

Use Python 3.10 or later. See [AGENTS.md](AGENTS.md) for local camera and
dashboard smoke tests.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```
