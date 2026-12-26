# Staging Admin UI Access (`admin-group` Private ALB)

The staging `admin-group` Application Load Balancer (`argo/environments/staging/ingress-values.yaml`) is configured as **`scheme: internal`** (VPC-private subnets `10.0.128.0/20` and `10.0.144.0/20`, `inbound-cidrs: 10.0.0.0/16`). None of the staging admin hostnames are reachable from the public internet:

| Hostname | Namespace | Kubernetes Service | Service Port | Notes |
| :--- | :--- | :--- | :---: | :--- |
| `argo.ai-staging.chat` | `argocd` | `argocd-server` | `80` | HTTP inside cluster (`server.insecure=true`); CLI also works in `--core` mode |
| `grafana.ai-staging.chat` | `monitoring` | `grafana` | `80` | Works directly over `kubectl port-forward` |
| `prometheus.ai-staging.chat` | `monitoring` | `prometheus-server` | `80` | Basic auth (`prometheus-web-config` secret); works directly over `kubectl port-forward` |
| `clickstack.ai-staging.chat` | `clickstack` | `clickstack-app` | `3000` (UI+API), `8000` (API) | See cookie caveat below for browser login over plain HTTP |
| `litellm.ai-staging.chat` | `platform` | `litellm-service` | `4000` | Admin UI at `/ui`; works directly over `kubectl port-forward` |
| `lago.ai-staging.chat` | `platform` | `platform-front-svc` | `80` | See CORS caveat below for browser login over `localhost` |
| `listmonk.ai-staging.chat` | `listmonk` | `listmonk-service` | `9000` | Admin UI at `/admin`; works directly over `kubectl port-forward` |

## Prerequisites

Configure `kubectl` against the staging EKS cluster (`us-east-1`, AWS account `818561370924`):

```bash
aws eks update-kubeconfig --region us-east-1 --name staging-main-cluster
```

## Option 1: `kubectl port-forward` (Immediate Access — No VPN Required)

Staging currently has no AWS Client VPN, Tailscale subnet router, or bastion host deployed in VPC `vpc-02955ffc37555fd56`. Use `kubectl port-forward` via the EKS control plane:

```bash
# Argo CD UI -> http://localhost:8080
kubectl port-forward -n argocd svc/argocd-server 8080:80

# Grafana UI -> http://localhost:3000
kubectl port-forward -n monitoring svc/grafana 3000:80

# Prometheus UI -> http://localhost:9090
kubectl port-forward -n monitoring svc/prometheus-server 9090:80

# ClickStack / HyperDX API & UI -> http://localhost:3001
kubectl port-forward -n clickstack svc/clickstack-app 3001:3000

# LiteLLM Admin UI -> http://localhost:4000/ui
kubectl port-forward -n platform svc/litellm-service 4000:4000

# Lago Admin UI -> http://localhost:8081
kubectl port-forward -n platform svc/platform-front-svc 8081:80

# Listmonk Admin UI -> http://localhost:9000/admin
kubectl port-forward -n listmonk svc/listmonk-service 9000:9000
```

### Argo CD CLI Without Ingress (`--core` Mode)

You do not need `argo.ai-staging.chat` to use the `argocd` CLI. Point your kubeconfig context namespace to `argocd` and pass `--core`:

```bash
kubectl config set-context --current --namespace=argocd
argocd app list --core
argocd app get ingress-staging --core
```

### Browser Caveats for ClickStack and Lago over `http://localhost`

- **ClickStack (`clickstack-app`)**: `FRONTEND_URL` is `https://clickstack.ai-staging.chat`, so Express issues session cookies with `Secure; Domain=clickstack.ai-staging.chat`.
  - Programmatic API / MCP calls with `Authorization: Bearer <HYPERDX_PERSONAL_API_KEY>` work directly over `kubectl port-forward` (`http://localhost:3001/api/...`).
  - Full browser UI login works cleanly over HTTPS via a VPC tunnel / VPN (Option 2 below) so the browser URL matches `https://clickstack.ai-staging.chat`.
- **Lago Admin UI (`platform-front-svc`)**: The React SPA calls `https://lago-api.ai-staging.chat`, and `platform-api` enforces CORS against `LAGO_FRONT_URL=https://lago.ai-staging.chat`.
  - Opening `http://localhost:8081` loads the UI bundle, but browser calls to `https://lago-api.ai-staging.chat` are blocked by CORS unless accessed as `https://lago.ai-staging.chat` through a VPC tunnel / VPN (Option 2 below).

## Option 2: Direct HTTPS via the Internal ALB (VPN / Tailscale / SSM Bastion)

The internal `admin-group` ALB terminates TLS using the existing wildcard ACM certificate (`*.ai-staging.chat`) on private subnets `10.0.128.0/20` and `10.0.144.0/20`. Once VPC connectivity is established (for example via an in-cluster Tailscale subnet router advertising `10.0.0.0/16`, AWS Client VPN, or an SSM Session Manager bastion running a SOCKS5 proxy inside VPC `vpc-02955ffc37555fd56`) and Route 53 CNAMEs point to the internal ALB DNS name, all seven `https://<host>.ai-staging.chat` URLs work directly in a browser with valid TLS, cookies, and CORS.
