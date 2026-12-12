#!/bin/sh
# Runs Caddy for the tailnet profile, and restarts it if it loses its network.
#
# The proxy borrows the Tailscale container's network. If Docker restarts
# that container on its own (a crash, say), the proxy is left holding the
# old, empty network and the app silently stops answering. This script
# notices that (three failed health checks in a row, about a minute) and
# exits, so Docker restarts the proxy and it rejoins Tailscale's network.

caddy run --config /etc/caddy/Caddyfile --adapter caddyfile &
caddy_pid=$!

stop() {
	kill "$caddy_pid" 2>/dev/null
	wait "$caddy_pid"
	exit 0
}
trap stop TERM INT

fails=0
while kill -0 "$caddy_pid" 2>/dev/null; do
	sleep 20 &
	wait $!
	if wget -q -T 5 -O /dev/null http://app:8000/api/health; then
		fails=0
	else
		fails=$((fails + 1))
	fi
	if [ "$fails" -ge 3 ]; then
		echo "proxy-run: cannot reach the app for a minute; restarting the proxy"
		kill "$caddy_pid" 2>/dev/null
		wait "$caddy_pid"
		exit 1
	fi
done

# Caddy itself stopped (for example, a Caddyfile error): let Docker restart it.
wait "$caddy_pid"
exit 1
