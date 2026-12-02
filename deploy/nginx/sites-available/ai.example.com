# /etc/nginx/sites-available/ai.example.com
#
# Public entry point of the multi-account relay. Replace every `ai.example.com`
# with your own fixed domain, then symlink into sites-enabled/ and run `nginx -t`.
#
# Every authenticated API path is decided by the client's key inside the relay
# (imgsanitize.py), which picks that key's account and forwards to that account's
# workspace. nginx therefore has no upstream map to switch: registration writes
# /etc/cnb-ai/config/accounts.json and the relay picks it up on the next request.
#
#   client -> nginx :443 -> cnb_imgsanitize (127.0.0.1:9004)
#          -> https://<that account's workspace>/<path>
#
# Registration path (workspace -> relay):
#   POST /ops/register -> 127.0.0.1:9003 (cnb-register.py) : X-Reg-Token

server {
    listen 80;
    server_name ai.example.com;

    # keep ACME http-01 reachable for certbot renewals
    location ^~ /.well-known/acme-challenge/ {
        root /var/www/certbot-temp;
        default_type text/plain;
    }

    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl http2;
    server_name ai.example.com;

    # The relay and the workspace proxy both do their own request-body admission
    # (413/503 JSON). Do not add an independent upload cap here: an nginx 413
    # would arrive as an HTML page before the relay could answer, and buffering
    # would spool whole uploads into nginx before that admission runs.
    client_max_body_size 0;
    proxy_request_buffering off;

    ssl_certificate     /etc/letsencrypt/live/ai.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/ai.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    # workspace -> relay self-registration (internet-facing by necessity), so
    # throttle token guessing instead of pinning a client IP.
    location = /ops/register {
        limit_req zone=cnbreg burst=10 nodelay;
        client_max_body_size 8k;
        proxy_pass http://127.0.0.1:9003/register;
    }

    # Every API path goes through the relay so that the client key can select the
    # account:
    #   * /v1/chat/completions additionally gets the 10 MiB image budget, the two
    #     client prompt fingerprints neutralised in system/developer/assistant
    #     text, and one repaired retry after a 400/11133 tool-pairing rejection,
    #   * /v1/models, /v1/messages and friends are forwarded byte-exact to the
    #     workspace that owns the key.
    #
    # Never retry the POST from here (no `error_page ... @chat_direct`): a named
    # location keeps method and buffered body, and the first upstream may already
    # have accepted the completion. Only transport failures become a 503. The
    # relay's own bounded JSON errors (401/413/503 + Retry-After) must reach the
    # client unchanged, so only 502/504 are intercepted.
    location / {
        proxy_pass http://cnb_imgsanitize;
        proxy_http_version 1.1;
        proxy_set_header Connection '';
        proxy_set_header Host $host;
        proxy_set_header Content-Type $content_type;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header x-api-key $http_x_api_key;
        proxy_set_header Accept $http_accept;
        proxy_set_header User-Agent $http_user_agent;
        # No buffering: responses are SSE streams.
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        # The relay owns upstream connect (3s is too tight for a cold TLS
        # handshake to a freshly started workspace); it fails fast itself.
        proxy_connect_timeout 3s;
        proxy_next_upstream off;
        proxy_intercept_errors on;
        error_page 502 504 =503 @upstream_unavailable;
    }

    # CNB force-recycles workspaces on a fixed lifetime (measured 2026-11-15:
    # alternating 12 h / 18 h). A dying subdomain answers 302 to the cnb.cool
    # error page; mid-recycle it answers 401 "invalid api key", which clients
    # treat as fatal. The relay already translates those per account; this named
    # location is the last resort for a relay-level transport failure.
    location @upstream_unavailable {
        default_type application/json;
        add_header Retry-After 30 always;
        add_header Cache-Control "no-store" always;
        return 503 '{"error":{"message":"upstream workspace unavailable; retry shortly","type":"upstream_unavailable"}}';
    }
}
