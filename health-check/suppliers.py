#!/usr/bin/env python3
import os
import re
import ssl
import sys
import time
import json
import argparse
import urllib.request
import urllib.error
import urllib.parse
import concurrent.futures

def extract_supplier_name(api_base):
    """Extract supplier name from api_base URL as the domain segment before the TLD."""
    try:
        parsed = urllib.parse.urlparse(api_base)
        hostname = parsed.hostname or api_base
        hostname = hostname.split(':')[0].lower()
        parts = hostname.split('.')
        if len(parts) >= 2:
            two_part_tlds = {'co.uk', 'com.au', 'com.pl', 'org.uk', 'gov.uk', 'co.ch'}
            if len(parts) >= 3 and f"{parts[-2]}.{parts[-1]}" in two_part_tlds:
                return parts[-3]
            return parts[-2]
        return parts[0]
    except Exception:
        return "unknown"

def load_env(env_path, verbose=True):
    """Load environment variables from a .env file."""
    if not os.path.exists(env_path):
        if verbose:
            print(f"Warning: .env file not found at {env_path}", file=sys.stderr)
        return
    with open(env_path, 'r') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' in line:
                key, val = line.split('=', 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                os.environ[key] = val

def parse_active_endpoints(models_dir, verbose=True):
    """Parse active LLM endpoints from the litellm models directory."""
    import yaml
    if not os.path.exists(models_dir):
        raise FileNotFoundError(f"models directory not found at {models_dir}")
        
    models = []
    
    for root_dir, _, files in sorted(os.walk(models_dir)):
        for file in sorted(files):
            if file.endswith('.yaml') or file.endswith('.yml'):
                file_path = os.path.join(root_dir, file)
                try:
                    with open(file_path, 'r') as f:
                        data = yaml.safe_load(f)
                    if not data or 'models' not in data:
                        continue

                    # If an environment section exists, only use models that are in production
                    env_section = data.get('environments') if 'environments' in data else data.get('environment')
                    if env_section is not None:
                        prod_identifiers = {'prod', 'production', 'prd'}
                        if isinstance(env_section, str):
                            env_list = [env_section]
                        elif isinstance(env_section, (list, tuple, set)):
                            env_list = list(env_section)
                        else:
                            env_list = [str(env_section)]
                        
                        env_names = {str(e).strip().lower() for e in env_list if e is not None}
                        if not env_names.intersection(prod_identifiers):
                            if verbose:
                                print(f"Skipping non-production model file {file_path} (environments: {env_names})", file=sys.stderr)
                            continue

                    for m in data['models']:
                        model_name = m.get('model_name')
                        if not model_name:
                            continue
                        litellm_params = m.get('litellm_params', {})
                        litellm_model = litellm_params.get('model', '')
                        api_base = litellm_params.get('api_base')
                        if not api_base and isinstance(litellm_model, str) and litellm_model.startswith('mistral/'):
                            mistral_base = os.environ.get('MISTRAL_API_BASE', 'https://api.eu.mistral.ai')
                            if not mistral_base.endswith('/v1'):
                                mistral_base = mistral_base.rstrip('/') + '/v1'
                            api_base = mistral_base
                        # Only test endpoints that have api_base (explicit or inferred from provider)
                        if api_base:
                            effective_params = dict(litellm_params)
                            effective_params['api_base'] = api_base
                            supplier_name = extract_supplier_name(api_base)
                            target_name = f"{model_name}:{supplier_name}"
                            models.append({
                                'model_name': model_name,
                                'supplier_name': supplier_name,
                                'target_name': target_name,
                                'litellm_params': effective_params
                            })
                except Exception as e:
                    if verbose:
                        print(f"Error parsing model file {file_path}: {e}", file=sys.stderr)
                    
    return models


_FORBIDDEN_SUPPLIER_ENV_VARS = frozenset({
    "LITELLM_MASTER_KEY",
    "LITELLM_SALT_KEY",
    "LAGO_API_KEY",
    "AUTH0_MGMT_CLIENT_ID",
    "AUTH0_MGMT_CLIENT_SECRET",
    "STRIPE_API_KEY",
    "ZUPLO_API_KEY",
    "ZP_DEVELOPER_API_KEY",
    "AGENTMAIL_API_KEY",
    "DATABASE_URL",
    "REDIS_URL",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "SLACK_WEBHOOK_URL",
    "PUBLICAI_ORIGIN_SECRET",
})


def resolve_api_key(api_key_str):
    """Resolve API key which may refer to an environment variable."""
    if not api_key_str:
        return ""
    if api_key_str.startswith("os.environ/"):
        env_var = api_key_str.split("/", 1)[1].strip()
        if env_var in _FORBIDDEN_SUPPLIER_ENV_VARS:
            raise ValueError(f"Refusing to resolve forbidden non-supplier secret env var: {env_var}")
        key = os.environ.get(env_var, "")
        if not key:
            # Fallback for Hugging Face tokens
            if env_var in ("HF_TOKEN", "HF_TEST_TOKEN", "HF_CURRENT_AI_CREDITS"):
                key = (
                    os.environ.get("HF_CURRENT_AI_CREDITS")
                    or os.environ.get("HF_TOKEN")
                    or os.environ.get("HF_TEST_TOKEN")
                    or ""
                )
        return key
    return api_key_str

def measure_ttft(model_name, litellm_model, api_base, api_key_str, ssl_verify=True, extra_headers=None):
    """Call the LLM endpoint and measure Time to First Token (TTFT) with a 30s timeout."""
    api_key = resolve_api_key(api_key_str)
    
    # Strip provider prefixes if present (openai/, huggingface/, mistral/)
    backend_model = litellm_model
    if backend_model.startswith("openai/"):
        backend_model = backend_model[len("openai/"):]
    if backend_model.startswith("huggingface/"):
        backend_model = backend_model[len("huggingface/"):]
    if backend_model.startswith("mistral/"):
        backend_model = backend_model[len("mistral/"):]
        
    url = api_base.rstrip('/') + '/chat/completions'
    
    payload = {
        "model": backend_model,
        "messages": [
            {"role": "user", "content": "Respond with a single word hello"}
        ],
        "stream": True,
        "max_tokens": 10
    }
    
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if extra_headers and isinstance(extra_headers, dict):
        for hk, hv in extra_headers.items():
            headers[hk] = str(hv)
        
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers=headers,
        method='POST'
    )
    
    # SSL context creation
    if not ssl_verify:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    else:
        context = None
        
    t0 = time.time()
    try:
        # Establish connection and send request with 30s timeout
        with urllib.request.urlopen(req, context=context, timeout=30) as response:
            # Read streaming response line by line to get the first token
            while True:
                line = response.readline()
                if not line:
                    break
                line_str = line.decode('utf-8').strip()
                if line_str.startswith('data:'):
                    data_str = line_str[5:].strip()
                    if data_str == '[DONE]':
                        break
                    try:
                        data = json.loads(data_str)
                        choices = data.get('choices', [])
                        if choices:
                            delta = choices[0].get('delta', {})
                            # Check for any generated content/token
                            if delta.get('content') or delta.get('reasoning_content') or delta.get('text') or delta:
                                ttft = time.time() - t0
                                return True, ttft, None
                    except json.JSONDecodeError:
                        pass
                        
            return False, None, "Response finished without returning any tokens"
            
    except urllib.error.HTTPError as e:
        # Try to read the error body for more details
        try:
            error_body = e.read().decode('utf-8')
            return False, None, f"HTTP Error {e.code}: {e.reason} - Details: {error_body}"
        except Exception:
            return False, None, f"HTTP Error {e.code}: {e.reason}"
    except urllib.error.URLError as e:
        return False, None, f"URL Error: {e.reason}"
    except Exception as e:
        return False, None, f"Exception: {type(e).__name__} - {str(e)}"

def main():
    parser = argparse.ArgumentParser(description="Test Provider endpoints")
    parser.add_argument("-json", "--json", action="store_true", help="Output results in JSON format")
    parser.add_argument("--workers", "-w", type=int, default=10, help="Number of concurrent worker threads (default: 10)")
    args = parser.parse_args()
    
    json_mode = args.json
    
    def log(msg, *args_msg, **kwargs):
        if not json_mode:
            print(msg, *args_msg, **kwargs)

    try:
        # Determine directory paths relative to the script
        script_dir = os.path.dirname(os.path.abspath(__file__))
        
        # Locate project root
        repo_root = script_dir
        while repo_root != os.path.dirname(repo_root):
            if os.path.exists(os.path.join(repo_root, 'charts')) or os.path.exists(os.path.join(repo_root, '.git')):
                break
            repo_root = os.path.dirname(repo_root)
            
        env_path = os.path.join(script_dir, '.env')
        if not os.path.exists(env_path):
            env_path = os.path.join(repo_root, '.env')
        
        def find_models_dir(base_path):
            if not base_path:
                return None
            candidates = [
                os.path.join(base_path, 'charts/platform/charts/litellm/models'),
                os.path.join(base_path, 'charts/litellm/models'),
                os.path.join(base_path, 'charts/web_services/charts/litellm/models'),
                os.path.join(base_path, 'litellm/models'),
                os.path.join(base_path, 'models'),
                base_path
            ]
            for c in candidates:
                if os.path.isdir(c):
                    for _, _, files in os.walk(c):
                        if any(f.endswith(('.yaml', '.yml')) for f in files):
                            return c
            return None

        log(f"Loading environment from: {env_path}")
        load_env(env_path, verbose=not json_mode)

        model_dirs = []

        import shutil
        import subprocess

        # 1. Primary models directory: prefer mounted local ConfigMap/directory (MODELS_DIR)
        #    and only fall back to git clone when ALLOW_GIT_CLONE is enabled (disabled in K8s).
        configured_models_dir = (os.environ.get("MODELS_DIR") or "").strip()
        allow_git_clone = os.environ.get("ALLOW_GIT_CLONE", "true").strip().lower() in ("1", "true", "yes", "on")

        if configured_models_dir:
            found_mounted = find_models_dir(configured_models_dir)
            if found_mounted:
                log(f"Using mounted models directory: {found_mounted}")
                model_dirs.append(found_mounted)
            else:
                log(f"Warning: No model YAML files found in configured MODELS_DIR={configured_models_dir}")

        if not model_dirs and allow_git_clone:
            repo_url = os.environ.get("MODELS_REPO_URL", "https://github.com/forpublicai/chat.publicai.co.git")
            repo_branch = os.environ.get("MODELS_REPO_BRANCH", "main")
            repo_dir = "/tmp/chat.publicai.co"
            if os.path.exists(repo_dir):
                try:
                    shutil.rmtree(repo_dir)
                except Exception as e:
                    log(f"Warning: Failed to clean {repo_dir}: {e}")

            log(f"Cloning primary models from {repo_url} (branch: {repo_branch})...")
            try:
                clone_cmd = ["git", "clone", "--depth", "1"]
                if repo_branch:
                    clone_cmd.extend(["-b", repo_branch])
                clone_cmd.extend([repo_url, repo_dir])
                subprocess.run(
                    clone_cmd,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                found_primary = find_models_dir(repo_dir)
                if found_primary:
                    model_dirs.append(found_primary)
                else:
                    log(f"Warning: No models directory found in cloned repo at {repo_dir}")
            except Exception as e:
                log(f"Error cloning primary repo {repo_url}: {e}")
                if not json_mode:
                    raise RuntimeError(f"Failed to clone primary models repository {repo_url}: {e}")

        # 2. Extra models directory (Optional, local path or git clone when ALLOW_GIT_CLONE=true)
        extra_models_dir = (os.environ.get("EXTRA_MODELS_DIR") or "").strip()
        if extra_models_dir:
            found_extra_local = find_models_dir(extra_models_dir)
            if found_extra_local:
                model_dirs.append(found_extra_local)

        extra_repo_url = os.environ.get("EXTRA_MODELS_REPO_URL", "").strip()
        extra_branch = os.environ.get("EXTRA_MODELS_REPO_BRANCH", "").strip()
        if extra_repo_url and allow_git_clone:
            extra_repo_dir = "/tmp/infra_models"
            if os.path.exists(extra_repo_dir):
                try:
                    shutil.rmtree(extra_repo_dir)
                except Exception as e:
                    log(f"Warning: Failed to clean {extra_repo_dir}: {e}")

            log(f"Cloning extra models from {extra_repo_url} (branch: {extra_branch})...")
            try:
                extra_clone_cmd = ["git", "clone", "--depth", "1"]
                if extra_branch:
                    extra_clone_cmd.extend(["-b", extra_branch])
                extra_clone_cmd.extend([extra_repo_url, extra_repo_dir])
                subprocess.run(
                    extra_clone_cmd,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                found_extra = find_models_dir(extra_repo_dir)
                if found_extra:
                    model_dirs.append(found_extra)
                else:
                    log(f"Warning: No models directory found in extra repo at {extra_repo_dir}")
            except Exception as e:
                log(f"Error cloning extra repo {extra_repo_url}: {e}")
                if not json_mode:
                    raise RuntimeError(f"Failed to clone extra models repository {extra_repo_url}: {e}")

        # Parse all models from discovered directories
        all_endpoints = []
        for m_dir in model_dirs:
            log(f"Parsing active endpoints from: {m_dir}")
            try:
                endpoints = parse_active_endpoints(m_dir, verbose=not json_mode)
                all_endpoints.extend(endpoints)
            except Exception as e:
                log(f"Warning: Failed to parse endpoints from {m_dir}: {e}")

        # Deduplicate endpoints by (model_name, api_base)
        seen_targets = set()
        active_endpoints = []
        for ep in all_endpoints:
            target_key = (ep.get('model_name'), ep.get('litellm_params', {}).get('api_base', '').rstrip('/'))
            if target_key not in seen_targets:
                seen_targets.add(target_key)
                active_endpoints.append(ep)

        if not active_endpoints:
            raise RuntimeError("No active HTTP endpoints found across configured model directories.")
            
        log(f"Found {len(active_endpoints)} unique active HTTP endpoints (from {len(all_endpoints)} parsed). Starting tests in parallel using {args.workers} workers...")
        log("-" * 120)
        
        results = [None] * len(active_endpoints)

        def test_single_endpoint(idx, ep):
            model_name = ep['model_name']
            supplier_name = ep.get('supplier_name') or extract_supplier_name(ep['litellm_params'].get('api_base', ''))
            target_name = ep.get('target_name') or f"{model_name}:{supplier_name}"
            litellm_model = ep['litellm_params'].get('model', '')
            api_base = ep['litellm_params'].get('api_base', '')
            api_key_str = ep['litellm_params'].get('api_key', '')
            
            ssl_verify_val = ep['litellm_params'].get('ssl_verify', True)
            if isinstance(ssl_verify_val, str):
                ssl_verify = ssl_verify_val.strip().lower() != 'false'
            else:
                ssl_verify = bool(ssl_verify_val)
            
            extra_headers = ep['litellm_params'].get('extra_headers')
            
            log(f"[{idx}/{len(active_endpoints)}] Testing endpoint: {target_name} at {api_base} ...")
            success, ttft, error = measure_ttft(model_name, litellm_model, api_base, api_key_str, ssl_verify, extra_headers=extra_headers)
            return {
                'model': target_name,
                'model_name': model_name,
                'supplier': supplier_name,
                'api_base': api_base,
                'success': success,
                'ttft': ttft,
                'error': error
            }

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {executor.submit(test_single_endpoint, idx, ep): idx - 1 for idx, ep in enumerate(active_endpoints, 1)}
            for future in concurrent.futures.as_completed(futures):
                idx_zero = futures[future]
                try:
                    results[idx_zero] = future.result()
                except Exception as e:
                    ep = active_endpoints[idx_zero]
                    model_name = ep['model_name']
                    supplier_name = ep.get('supplier_name') or extract_supplier_name(ep['litellm_params'].get('api_base', ''))
                    target_name = ep.get('target_name') or f"{model_name}:{supplier_name}"
                    api_base = ep['litellm_params'].get('api_base', '')
                    log(f"[{idx_zero+1}/{len(active_endpoints)}] {target_name}: FAILED (Exception: {e})")
                    results[idx_zero] = {
                        'model': target_name,
                        'model_name': model_name,
                        'supplier': supplier_name,
                        'api_base': api_base,
                        'success': False,
                        'ttft': None,
                        'error': f"Thread Exception: {e}"
                    }
            
        failures = [r for r in results if not r['success']]
        
        if json_mode:
            if failures:
                err_msgs = [f"{f['model']}: {f['error']}" for f in failures]
                err_obj = {
                    "message": f"{len(failures)} endpoint(s) failed testing: {', '.join(err_msgs)}",
                    "code": "MODEL_TESTS_FAILED"
                }
                output = {
                    "success": False,
                    "error": err_obj,
                    "results": results
                }
            else:
                output = {
                    "success": True,
                    "error": None,
                    "results": results
                }
            print(json.dumps(output, indent=2))
            if failures:
                sys.exit(1)
            else:
                sys.exit(0)
                
        log("\n" + "=" * 120)
        log(f"{'Endpoint (Model:Supplier)':<55} | {'Status':<12} | {'TTFT (s)':<10} | {'Endpoint URL':<50}")
        log("-" * 120)
        
        for res in results:
            status_str = "SUCCESS" if res['success'] else "FAILED"
            ttft_str = f"{res['ttft']:.3f}s" if res['success'] else "N/A"
            log(f"{res['model']:<55} | {status_str:<12} | {ttft_str:<10} | {res['api_base']:<50}")
            
        log("=" * 120)
        
        if failures:
            log("\n" + "!" * 120)
            log("FAILURE DETAILS:")
            log("-" * 120)
            for idx, f in enumerate(failures, 1):
                log(f"{idx}. Endpoint: {f['model']}")
                log(f"   URL:      {f['api_base']}")
                log(f"   Error:    {f['error']}")
                log("-" * 120)
            sys.exit(1)
        else:
            sys.exit(0)

    except Exception as e:
        if json_mode:
            code = "UNKNOWN_ERROR"
            msg = str(e)
            if "models directory not found" in msg:
                code = "MODELS_DIR_NOT_FOUND"
            elif "No active HTTP endpoints" in msg:
                code = "NO_ENDPOINTS_FOUND"
                
            err_obj = {
                "message": msg,
                "code": code
            }
            output = {
                "success": False,
                "error": err_obj,
                "results": []
            }
            print(json.dumps(output, indent=2))
            sys.exit(1)
        else:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

if __name__ == "__main__":
    main()
