#!/usr/bin/env python3
"""Comprehensive regression tests for pod containment, secret scoping, RBAC, and native EKS eBPF NetworkPolicies."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[3]


def _render_chart(chart_rel: str, release: str, namespace: str, *values_rels: str, extra_args: list[str] | None = None) -> list[dict]:
    cmd = ["helm", "template", release, str(REPO_ROOT / chart_rel), "-n", namespace]
    for rel in values_rels:
        cmd.extend(["-f", str(REPO_ROOT / rel)])
    if extra_args:
        cmd.extend(extra_args)
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if isinstance(doc, dict)]


@unittest.skipUnless(shutil.which("helm"), "helm binary is required")
class TestSecurityHardening(unittest.TestCase):
    def test_status_hardened_and_clickstack_bridge_removed(self) -> None:
        self.assertFalse(
            (REPO_ROOT / "status" / "app" / "api" / "clickstack").exists(),
            "status ClickStack reverse-proxy route must be removed",
        )
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                docs = _render_chart(
                    "charts/monitoring-resources",
                    "monitoring-resources",
                    "monitoring",
                    "charts/monitoring-resources/values.yaml",
                    f"argo/environments/{env}/monitoring-resources-values.yaml",
                )
                deploy = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "status")
                pod_spec = deploy["spec"]["template"]["spec"]
                container = pod_spec["containers"][0]
                env_names = {e["name"] for e in container.get("env", [])}

                self.assertIs(pod_spec.get("automountServiceAccountToken"), False)
                self.assertIs(pod_spec["securityContext"]["runAsNonRoot"], True)
                self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
                self.assertIs(container["securityContext"]["allowPrivilegeEscalation"], False)
                self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
                self.assertNotIn("CLICKSTACK_INTERNAL_URL", env_names)

                # Native NetworkPolicy for status must exist and block internet/DB/K8s API
                status_np = next(
                    d for d in docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == "status-netpol"
                )
                self.assertEqual(status_np["spec"]["policyTypes"], ["Ingress", "Egress"])
                egress_yaml = yaml.safe_dump(status_np["spec"]["egress"])
                self.assertNotIn("0.0.0.0/0", egress_yaml)
                self.assertNotIn("5432", egress_yaml)
                self.assertNotIn("6379", egress_yaml)

                # Native ValidatingAdmissionPolicy guardrails present
                vaps = [d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy"]
                self.assertEqual(len(vaps), 1)

    def test_model_list_drops_master_key_and_runs_hardened(self) -> None:
        docs = _render_chart(
            "charts/platform",
            "platform",
            "platform",
            "charts/platform/values.yaml",
            "argo/environments/prod/platform-values.yaml",
        )
        es = next(d for d in docs if d.get("kind") == "ExternalSecret" and d["metadata"]["name"] == "model-list-secrets")
        props = [item["remoteRef"]["property"] for item in es["spec"]["data"]]
        self.assertEqual(props, ["LITELLM_MODEL_LIST_API_KEY"])
        self.assertNotIn("LITELLM_MASTER_KEY", props)

        deploy = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "model-list")
        pod_spec = deploy["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]
        self.assertIs(pod_spec.get("automountServiceAccountToken"), False)
        self.assertIs(pod_spec["securityContext"]["runAsNonRoot"], True)
        self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertIs(container["securityContext"]["allowPrivilegeEscalation"], False)
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])

    def test_health_check_and_platform_e2e_split_and_scoped_secrets(self) -> None:
        docs = _render_chart(
            "charts/platform",
            "platform",
            "platform",
            "charts/platform/values.yaml",
            "argo/environments/prod/platform-values.yaml",
        )
        hc_es = next(d for d in docs if d.get("kind") == "ExternalSecret" and d["metadata"]["name"] == "health-check-secrets")
        self.assertNotIn("dataFrom", hc_es["spec"], "health-check-secrets must not use wildcard dataFrom extraction")
        hc_props = {item["remoteRef"]["property"] for item in hc_es["spec"]["data"]}
        self.assertEqual(hc_props, {"LITELLM_HEALTH_CHECK_API_KEY", "ZUPLO_TEST", "PUBLICAI_ORIGIN_SECRET"})

        prov_es = next(
            d for d in docs if d.get("kind") == "ExternalSecret" and d["metadata"]["name"] == "health-check-provider-secrets"
        )
        prov_keys = {item["secretKey"] for item in prov_es["spec"]["data"]}
        for forbidden in ("LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "LAGO_API_KEY", "AUTH0_MGMT_CLIENT_SECRET", "STRIPE_API_KEY"):
            self.assertNotIn(forbidden, prov_keys)

        e2e_es = next(d for d in docs if d.get("kind") == "ExternalSecret" and d["metadata"]["name"] == "platform-e2e-secrets")
        self.assertNotIn("dataFrom", e2e_es["spec"])
        e2e_keys = {item["secretKey"] for item in e2e_es["spec"]["data"]}
        self.assertEqual(
            e2e_keys,
            {"AGENTMAIL_API_KEY", "LAGO_API_KEY", "ZUPLO_API_KEY", "AUTH0_MGMT_CLIENT_ID", "AUTH0_MGMT_CLIENT_SECRET", "PUBLICAI_ORIGIN_SECRET"},
        )

        # Verify health-check prober disables git clone and mounts ConfigMap models
        hc_deploy = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "health-check")
        hc_spec = hc_deploy["spec"]["template"]["spec"]
        hc_container = hc_spec["containers"][0]
        hc_env = {e["name"]: e.get("value") for e in hc_container.get("env", [])}
        self.assertIs(hc_spec.get("automountServiceAccountToken"), False)
        self.assertEqual(hc_env.get("HEALTH_CHECK_MODE"), "prober")
        self.assertEqual(hc_env.get("ALLOW_GIT_CLONE"), "false")
        self.assertEqual(hc_env.get("MODELS_DIR"), "/etc/health-check/models")
        self.assertIs(hc_container["securityContext"]["readOnlyRootFilesystem"], True)

        # Verify ConfigMap health-check-models-config exists and parses cleanly as YAML
        hc_cm = next(d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "health-check-models-config")
        parsed_models = yaml.safe_load(hc_cm["data"]["models.yaml"])
        self.assertIsInstance(parsed_models.get("models"), list)
        self.assertGreater(len(parsed_models["models"]), 0)

        # Verify platform-e2e pod hardening
        e2e_deploy = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "platform-e2e")
        e2e_spec = e2e_deploy["spec"]["template"]["spec"]
        self.assertIs(e2e_spec.get("automountServiceAccountToken"), False)
        self.assertIs(e2e_spec["securityContext"]["runAsNonRoot"], True)

    def test_network_policies_enforced_across_namespaces(self) -> None:
        platform_docs = _render_chart(
            "charts/platform", "platform", "platform", "charts/platform/values.yaml", "argo/environments/prod/platform-values.yaml"
        )
        platform_nps = {d["metadata"]["name"] for d in platform_docs if d.get("kind") == "NetworkPolicy"}
        for expected in (
            "platform-default-deny",
            "litellm-netpol",
            "model-list-netpol",
            "health-check-netpol",
            "platform-e2e-netpol",
            "lago-api-ingress-netpol",
        ):
            self.assertIn(expected, platform_nps)

        chat_docs = _render_chart(
            "charts/chat", "chat", "chat", "charts/chat/values.yaml", "argo/environments/prod/chat-values.yaml"
        )
        chat_nps = {d["metadata"]["name"] for d in chat_docs if d.get("kind") == "NetworkPolicy"}
        for expected in ("chat-default-deny", "openwebui-netpol", "tika-netpol", "searxng-netpol"):
            self.assertIn(expected, chat_nps)

        # Verify SearXNG no longer mounts openwebui-sa
        searxng_docs = _render_chart(
            "charts/chat",
            "chat",
            "chat",
            "charts/chat/values.yaml",
            "argo/environments/prod/chat-values.yaml",
            extra_args=["--set", "searxng.enabled=true"],
        )
        searxng_deploy = next(d for d in searxng_docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "searxng")
        self.assertNotIn("serviceAccountName", searxng_deploy["spec"]["template"]["spec"])
        self.assertIs(searxng_deploy["spec"]["template"]["spec"].get("automountServiceAccountToken"), False)

        cf_docs = _render_chart(
            "charts/cloudflared",
            "cloudflared",
            "cloudflared",
            "charts/cloudflared/values.yaml",
            "argo/environments/prod/cloudflared-values.yaml",
        )
        cf_nps = {d["metadata"]["name"] for d in cf_docs if d.get("kind") == "NetworkPolicy"}
        self.assertIn("cloudflared-netpol", cf_nps)
        cf_deploy = next(d for d in cf_docs if d.get("kind") == "Deployment")
        self.assertIs(cf_deploy["spec"]["template"]["spec"].get("automountServiceAccountToken"), False)

        lm_docs = _render_chart(
            "charts/listmonk",
            "listmonk",
            "listmonk",
            "charts/listmonk/values.yaml",
            "argo/environments/prod/listmonk-values.yaml",
        )
        lm_nps = {d["metadata"]["name"] for d in lm_docs if d.get("kind") == "NetworkPolicy"}
        self.assertIn("listmonk-default-deny", lm_nps)
        self.assertIn("listmonk-app-netpol", lm_nps)

    def test_clickstack_rbac_has_no_nodes_proxy_escalation(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                raw = (REPO_ROOT / f"argo/environments/{env}/clickstack-values.yaml").read_text(encoding="utf-8")
                self.assertNotIn("nodes/proxy", raw, f"{env} clickstack-values.yaml must not grant nodes/proxy RBAC")

    def test_staging_no_hardcoded_clickhouse_passwords(self) -> None:
        for rel in (
            "argo/environments/staging/monitoring-resources-values.yaml",
            "argo/environments/staging/grafana-values.yaml",
            "argo/environments/staging/clickstack-values.yaml",
        ):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("pai-stg-ch-app-5d2a84f6", text, f"Found hardcoded ClickHouse password in {rel}")
            self.assertNotIn("pai-stg-ch-otel-7c3e91a4", text, f"Found hardcoded ClickHouse otel password in {rel}")
            self.assertNotIn("pai-stg-mongo-9b1f63e2", text, f"Found hardcoded Mongo password in {rel}")

    def test_ingress_blocks_internal_status_and_model_list_routes(self) -> None:
        docs = _render_chart(
            "charts/ingress",
            "ingress",
            "platform",
            "charts/ingress/values.yaml",
            "argo/environments/prod/ingress-values.yaml",
        )
        by_name = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "Ingress"}

        ml_paths = [p["path"] for p in by_name["model-list-public-ingress"]["spec"]["rules"][0]["http"]["paths"]]
        self.assertEqual(ml_paths, ["/info", "/model/info", "/healthz"])

        st_paths = by_name["status-public-ingress"]["spec"]["rules"][0]["http"]["paths"]
        blocked = {p["path"]: p["backend"]["service"]["name"] for p in st_paths}
        self.assertEqual(blocked["/api/prom-metrics"], "block-status-internal")
        self.assertEqual(blocked["/api/clickstack"], "block-status-internal")

    def test_litellm_calls_lago_over_internal_cluster_service(self) -> None:
        for env in ("prod", "staging"):
            with self.subTest(env=env):
                docs = _render_chart(
                    "charts/platform",
                    "platform",
                    "platform",
                    "charts/platform/values.yaml",
                    f"argo/environments/{env}/platform-values.yaml",
                )
                deploy = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "litellm")
                env_map = {e["name"]: e.get("value") for e in deploy["spec"]["template"]["spec"]["containers"][0].get("env", [])}
                self.assertEqual(
                    env_map.get("LAGO_API_BASE"),
                    "http://platform-api-svc.platform.svc.cluster.local:3000",
                )

    def test_prod_workloads_use_pod_identity_with_no_k8s_api_token_automount(self) -> None:
        platform_docs = _render_chart(
            "charts/platform", "platform", "platform", "charts/platform/values.yaml", "argo/environments/prod/platform-values.yaml"
        )
        for sa_name in ("litellm-sa", "platform-serviceaccount"):
            sa = next(d for d in platform_docs if d.get("kind") == "ServiceAccount" and d["metadata"]["name"] == sa_name)
            self.assertIs(sa.get("automountServiceAccountToken"), False, f"{sa_name} must disable K8s SA token automount")
            self.assertNotIn("eks.amazonaws.com/role-arn", sa["metadata"].get("annotations") or {})

        # Non-Pod-Identity pods must NOT have egress to 169.254.170.23
        for np_name in ("model-list-netpol", "health-check-netpol", "platform-e2e-netpol"):
            np = next(d for d in platform_docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == np_name)
            self.assertNotIn("169.254.170.23", yaml.safe_dump(np))

        # Pod-Identity workloads must allow 169.254.170.23/32:80
        for np_name in ("litellm-netpol", "platform-lago-egress", "lago-workers-and-jobs-egress-netpol"):
            np = next(d for d in platform_docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == np_name)
            self.assertIn("169.254.170.23/32", yaml.safe_dump(np))

        chat_docs = _render_chart(
            "charts/chat", "chat", "chat", "charts/chat/values.yaml", "argo/environments/prod/chat-values.yaml"
        )
        ow_sa = next(d for d in chat_docs if d.get("kind") == "ServiceAccount" and d["metadata"]["name"] == "openwebui-sa")
        self.assertIs(ow_sa.get("automountServiceAccountToken"), False)
        self.assertNotIn("eks.amazonaws.com/role-arn", ow_sa["metadata"].get("annotations") or {})
        ow_np = next(d for d in chat_docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == "openwebui-netpol")
        self.assertIn("169.254.170.23/32", yaml.safe_dump(ow_np))

        lm_docs = _render_chart(
            "charts/listmonk", "listmonk", "listmonk", "charts/listmonk/values.yaml", "argo/environments/prod/listmonk-values.yaml"
        )
        lm_sa = next(d for d in lm_docs if d.get("kind") == "ServiceAccount" and d["metadata"]["name"] == "listmonk-sync-sa")
        self.assertIs(lm_sa.get("automountServiceAccountToken"), False)
        self.assertNotIn("eks.amazonaws.com/role-arn", lm_sa["metadata"].get("annotations") or {})
        lm_np = next(d for d in lm_docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == "listmonk-user-sync-pod-identity-netpol")
        self.assertIn("169.254.170.23/32", yaml.safe_dump(lm_np))

    def test_prod_lago_front_routes_graphql_same_origin_via_cloudflared(self) -> None:
        prod_docs = _render_chart(
            "charts/platform", "platform", "platform", "charts/platform/values.yaml", "argo/environments/prod/platform-values.yaml"
        )
        front_deploy = next(d for d in prod_docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "platform-front")
        front_env = {e["name"]: e.get("value") for e in front_deploy["spec"]["template"]["spec"]["containers"][0].get("env", [])}
        self.assertEqual(front_env.get("API_URL"), "https://lago.publicai.co")
        self.assertEqual(front_env.get("CODEGEN_API"), "https://lago.publicai.co")

        api_deploy = next(d for d in prod_docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "platform-api")
        api_env = {e["name"]: e.get("value") for e in api_deploy["spec"]["template"]["spec"]["containers"][0].get("env", [])}
        self.assertEqual(api_env.get("LAGO_API_URL"), "https://lago-api.publicai.co")

        lago_np = next(d for d in prod_docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == "lago-api-ingress-netpol")
        self.assertIn("cloudflared", yaml.safe_dump(lago_np))

        cf_docs = _render_chart(
            "charts/cloudflared", "cloudflared", "cloudflared", "charts/cloudflared/values.yaml", "argo/environments/prod/cloudflared-values.yaml"
        )
        cf_np = next(d for d in cf_docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == "cloudflared-netpol")
        self.assertIn("platform-api", yaml.safe_dump(cf_np))

        staging_docs = _render_chart(
            "charts/platform", "platform", "platform", "charts/platform/values.yaml", "argo/environments/staging/platform-values.yaml"
        )
        st_front = next(d for d in staging_docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "platform-front")
        st_env = {e["name"]: e.get("value") for e in st_front["spec"]["template"]["spec"]["containers"][0].get("env", [])}
        self.assertEqual(st_env.get("API_URL"), "https://lago-api.ai-staging.chat")

    def test_zuplo_proxy_runs_unprivileged_and_hardened(self) -> None:
        docs = _render_chart(
            "charts/platform",
            "platform",
            "platform",
            "charts/platform/values.yaml",
            "argo/environments/staging/platform-values.yaml",
        )
        cm = next(d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "zuplo-proxy-config")
        conf = cm["data"]["default.conf"]
        self.assertIn("listen 8080 default_server;", conf)
        self.assertIn("listen 8080;", conf)
        self.assertNotIn("listen 80 ", conf)
        self.assertNotIn("listen 80;", conf)

        deploy = next(d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "zuplo-proxy")
        pod_spec = deploy["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]

        self.assertEqual(container["image"], "nginx/nginx-unprivileged:1.30-alpine")
        self.assertIs(pod_spec.get("automountServiceAccountToken"), False)
        self.assertIs(pod_spec["securityContext"]["runAsNonRoot"], True)
        self.assertEqual(pod_spec["securityContext"]["runAsUser"], 101)
        self.assertEqual(pod_spec["securityContext"]["runAsGroup"], 101)
        self.assertEqual(pod_spec["securityContext"]["fsGroup"], 101)
        self.assertEqual(pod_spec["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")
        self.assertIs(container["securityContext"]["allowPrivilegeEscalation"], False)
        self.assertIs(container["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertEqual(container["ports"][0]["containerPort"], 8080)
        self.assertEqual(container["livenessProbe"]["httpGet"]["port"], 8080)
        self.assertEqual(container["readinessProbe"]["httpGet"]["port"], 8080)

        mount_paths = {m["mountPath"] for m in container["volumeMounts"]}
        self.assertIn("/tmp", mount_paths)
        self.assertIn("/var/cache/nginx", mount_paths)
        volumes_by_name = {v["name"]: v for v in pod_spec["volumes"]}
        self.assertIn("emptyDir", volumes_by_name["tmp"])
        self.assertIn("emptyDir", volumes_by_name["nginx-cache"])

        svc = next(d for d in docs if d.get("kind") == "Service" and d["metadata"]["name"] == "zuplo-proxy-service")
        self.assertEqual(svc["spec"]["ports"][0]["port"], 80)
        self.assertEqual(svc["spec"]["ports"][0]["targetPort"], 8080)

        np = next(d for d in docs if d.get("kind") == "NetworkPolicy" and d["metadata"]["name"] == "zuplo-proxy-netpol")
        ingress_ports = [p["port"] for rule in np["spec"]["ingress"] for p in rule.get("ports", [])]
        self.assertEqual(ingress_ports, [8080])


if __name__ == "__main__":
    unittest.main()
