#!/usr/bin/env python3
"""Nightly-Runner für die Tekton-Testsuite.

Startet für jede Test-Pipeline (Label tekton-tests/test=true) einen PipelineRun,
wartet auf alle und gibt eine Zusammenfassung aus. Exit-Code 1, sobald ein Test
fehlschlägt oder in den Timeout läuft.

Spricht direkt mit der Kubernetes-API (nur Standardbibliothek, kein oc nötig).
Im Cluster werden Token und CA des ServiceAccounts verwendet. Für einen lokalen
Testlauf lassen sich KUBE_API und KUBE_TOKEN setzen, z. B.:

    KUBE_API=$(oc whoami --show-server) KUBE_TOKEN=$(oc whoami -t) \
    NAMESPACE=tekton-tests REGISTRY=... REPOSITORY=... ARTIFACTORY_URL=... \
    python3 run_tests.py
"""
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
TEKTON = "/apis/tekton.dev/v1/namespaces/{ns}"


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None or value == "":
        sys.exit(f"FEHLER: Umgebungsvariable {name} muss gesetzt sein")
    return value


def log(msg):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


class Kube:
    def __init__(self):
        if os.environ.get("KUBE_API"):
            self.base = os.environ["KUBE_API"].rstrip("/")
            self.token = env("KUBE_TOKEN")
            self.ctx = ssl.create_default_context()
            if os.environ.get("KUBE_INSECURE") == "true":
                self.ctx.check_hostname = False
                self.ctx.verify_mode = ssl.CERT_NONE
        else:
            host = env("KUBERNETES_SERVICE_HOST")
            port = env("KUBERNETES_SERVICE_PORT", "443")
            self.base = f"https://{host}:{port}"
            with open(f"{SA_DIR}/token") as f:
                self.token = f.read().strip()
            self.ctx = ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt")

    def request(self, method, path, body=None, query=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, context=self.ctx, timeout=30) as resp:
            return json.load(resp)


def pipelinerun(pipeline, cfg, run_id):
    return {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {
            "generateName": f"{pipeline}-",
            "labels": {
                "tekton-tests/suite": "nightly",
                "tekton-tests/run-id": run_id,
                "tekton-tests/pipeline": pipeline,
            },
        },
        "spec": {
            "pipelineRef": {"name": pipeline},
            "params": [
                {"name": "registry", "value": cfg["REGISTRY"]},
                {"name": "repository", "value": cfg["REPOSITORY"]},
                {"name": "artifactory-url", "value": cfg["ARTIFACTORY_URL"]},
            ],
            "taskRunTemplate": {"serviceAccountName": cfg["PIPELINE_SA"]},
            "timeouts": {"pipeline": cfg["TEST_TIMEOUT"]},
            "workspaces": [
                {
                    "name": "shared",
                    "volumeClaimTemplate": {"spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "resources": {"requests": {"storage": cfg["WORKSPACE_SIZE"]}},
                    }},
                },
                {"name": "credentials", "secret": {"secretName": cfg["CREDENTIALS_SECRET"]}},
            ],
        },
    }


def succeeded_condition(pr):
    for cond in pr.get("status", {}).get("conditions", []):
        if cond.get("type") == "Succeeded":
            return cond
    return {}


def main():
    cfg = {
        "NAMESPACE": env("NAMESPACE"),
        "REGISTRY": env("REGISTRY"),
        "REPOSITORY": env("REPOSITORY"),
        "ARTIFACTORY_URL": env("ARTIFACTORY_URL"),
        "CREDENTIALS_SECRET": env("CREDENTIALS_SECRET", "artifactory-credentials"),
        "PIPELINE_SA": env("PIPELINE_SA", "pipeline"),
        "TEST_SELECTOR": env("TEST_SELECTOR", "tekton-tests/test=true"),
        "WORKSPACE_SIZE": env("WORKSPACE_SIZE", "1Gi"),
        "TEST_TIMEOUT": env("TEST_TIMEOUT", "30m"),
    }
    wait_timeout = int(env("WAIT_TIMEOUT_SECONDS", "3600"))
    poll = int(env("POLL_SECONDS", "20"))

    ns = cfg["NAMESPACE"]
    tekton = TEKTON.format(ns=ns)
    run_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    kube = Kube()

    log(f"Testlauf {run_id} in Namespace {ns}")

    try:
        kube.request("GET", f"/api/v1/namespaces/{ns}/secrets/{cfg['CREDENTIALS_SECRET']}")
    except urllib.error.HTTPError as e:
        sys.exit(f"FEHLER: Secret {cfg['CREDENTIALS_SECRET']} nicht lesbar (HTTP {e.code})")

    # Runs früherer Nächte aufräumen; der letzte Lauf bleibt bis zum nächsten Start sichtbar
    try:
        kube.request("DELETE", f"{tekton}/pipelineruns",
                     query={"labelSelector": "tekton-tests/suite=nightly"})
    except urllib.error.HTTPError as e:
        log(f"Warnung: alte PipelineRuns nicht gelöscht (HTTP {e.code})")

    items = kube.request("GET", f"{tekton}/pipelines",
                         query={"labelSelector": cfg["TEST_SELECTOR"]})["items"]
    pipelines = sorted(p["metadata"]["name"] for p in items)
    if not pipelines:
        sys.exit(f"FEHLER: keine Test-Pipelines mit Label {cfg['TEST_SELECTOR']} gefunden")
    log(f"Gefundene Tests ({len(pipelines)}): {' '.join(pipelines)}")

    runs, results = {}, {}
    for p in pipelines:
        try:
            created = kube.request("POST", f"{tekton}/pipelineruns",
                                   body=pipelinerun(p, cfg, run_id))
        except urllib.error.HTTPError as e:
            results[p] = f"FAIL (Start: HTTP {e.code})"
            log(f"FAIL  {p}: PipelineRun konnte nicht angelegt werden (HTTP {e.code})")
            continue
        runs[p] = created["metadata"]["name"]
        log(f"Gestartet: {p} -> {runs[p]}")

    deadline = time.time() + wait_timeout
    while True:
        for p, pr_name in runs.items():
            if p in results:
                continue
            try:
                cond = succeeded_condition(kube.request("GET", f"{tekton}/pipelineruns/{pr_name}"))
            except urllib.error.HTTPError as e:
                log(f"Warnung: Status von {pr_name} nicht lesbar (HTTP {e.code})")
                continue
            if cond.get("status") == "True":
                results[p] = "PASS"
                log(f"PASS  {p}")
            elif cond.get("status") == "False":
                results[p] = f"FAIL ({cond.get('reason', 'unbekannt')})"
                log(f"FAIL  {p} ({cond.get('reason')})")
        if len(results) == len(pipelines):
            break
        if time.time() >= deadline:
            for p in pipelines:
                results.setdefault(p, "TIMEOUT")
            break
        time.sleep(poll)

    failed = [p for p in pipelines if results[p] != "PASS"]
    print()
    print(f"================ Ergebnis Testlauf {run_id} ================")
    for p in pipelines:
        print(f"{p:<40} {results[p]:<30} {runs.get(p, '-')}")
    print("=" * 61)
    print(f"{len(pipelines)} Tests, {len(pipelines) - len(failed)} bestanden, "
          f"{len(failed)} fehlgeschlagen")

    if failed:
        print(f"Details: oc get pipelinerun -n {ns} -l tekton-tests/run-id={run_id}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
