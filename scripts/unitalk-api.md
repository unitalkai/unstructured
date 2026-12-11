# Unitalk HTTP wrapper

`unitalk-api.py` is a limited HTTP wrapper, not the full Unstructured API. It
accepts `POST /general/v0/general` with a multipart `files` upload, up to 20 MiB.
The API key must be provided as `unstructured-api-key` or `Authorization: Bearer`.
The gateway's authenticated `/v1/models` endpoint must accept the key before an
upload is read. Validation failures and gateway outages fail closed. A model-list
response validates gateway authentication, not the key's remaining budget or
permission to use a specific model.

PDFs and images use `azure_ai/gpt-5.6-terra` for image and table enrichment;
other documents are partitioned locally. Sending `embed=true` uses
`azure_ai/text-embedding-3-small`. Image and table crops are sent to the gateway.
Only the Unstructured SDK's default multipart options are accepted; changing
other options is rejected, not silently ignored. This wrapper does not implement
the full SDK API or its complete behavior.

The script requires the dependencies in the repository's all-extras container
image. It binds to `127.0.0.1:8000` by default. In a container, set
`UNITALK_API_HOST=0.0.0.0` and publish the port on host loopback only.
`Dockerfile.api` builds a separate image containing the wrapper; the published
base image does not contain it.

Before exposing the service, verify gateway key validation and model access
against the deployed gateway with an authorized test key, and assess the
resource limits and isolation appropriate for untrusted document processing.
An OpenTunnel URL is not an authentication mechanism.

The VM deployment uses a DNS-only A record and an nginx HTTPS reverse proxy.
Only ports 80 and 443 are public; port 80 handles Let's Encrypt validation and
redirects other requests to HTTPS. Certbot renews the certificate automatically.
