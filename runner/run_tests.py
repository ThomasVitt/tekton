#!/usr/bin/env python3
"""Nightly-Runner für die Tekton-Testsuite.

Startet für jede Test-Pipeline (Label tekton-tests/test=true) einen PipelineRun,
wartet auf alle und gibt eine Zusammenfassung aus. Exit-Code 1, sobald ein Test
fehlschlägt oder in den Timeout läuft.

Nutzt den offiziellen Kubernetes-Python-Client. Im Cluster gilt der
ServiceAccount des Pods, lokal die aktuelle kubeconfig (z. B. nach "oc login"):

    NAMESPACE=tekton-tests REGISTRY=... REPOSITORY=... ARTIFACTORY_URL=... \
    python3 run_tests.py
"""
import os
import sys
import time

from kubernetes import client, config
from kubernetes.client.rest import ApiException

TEKTON = {"group": "tekton.dev", "version": "v1"}


def env(name, default=None):
    value = os.environ.get(name, default)
    if not value:
        sys.exit(f"FEHLER: Umgebungsvariable {name} muss gesetzt sein")
    return value


def log(msg):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


def load_config():
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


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
    run_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime())

    load_config()
    core = client.CoreV1Api()
    crd = client.CustomObjectsApi()

    log(f"Testlauf {run_id} in Namespace {ns}")

    try:
        core.read_namespaced_secret(cfg["CREDENTIALS_SECRET"], ns)
    except ApiException as e:
        sys.exit(f"FEHLER: Secret {cfg['CREDENTIALS_SECRET']} nicht lesbar (HTTP {e.status})")

    # Runs früherer Nächte aufräumen; der letzte Lauf bleibt bis zum nächsten Start sichtbar
    try:
        crd.delete_collection_namespaced_custom_object(
            **TEKTON, namespace=ns, plural="pipelineruns",
            label_selector="tekton-tests/suite=nightly")
    except ApiException as e:
        log(f"Warnung: alte PipelineRuns nicht gelöscht (HTTP {e.status})")

    items = crd.list_namespaced_custom_object(
        **TEKTON, namespace=ns, plural="pipelines",
        label_selector=cfg["TEST_SELECTOR"])["items"]
    pipelines = sorted(p["metadata"]["name"] for p in items)
    if not pipelines:
        sys.exit(f"FEHLER: keine Test-Pipelines mit Label {cfg['TEST_SELECTOR']} gefunden")
    log(f"Gefundene Tests ({len(pipelines)}): {' '.join(pipelines)}")

    runs, results = {}, {}
    for p in pipelines:
        try:
            created = crd.create_namespaced_custom_object(
                **TEKTON, namespace=ns, plural="pipelineruns",
                body=pipelinerun(p, cfg, run_id))
        except ApiException as e:
            results[p] = f"FAIL (Start: HTTP {e.status})"
            log(f"FAIL  {p}: PipelineRun konnte nicht angelegt werden (HTTP {e.status})")
            continue
        runs[p] = created["metadata"]["name"]
        log(f"Gestartet: {p} -> {runs[p]}")

    deadline = time.time() + wait_timeout
    while True:
        for p, pr_name in runs.items():
            if p in results:
                continue
            try:
                pr = crd.get_namespaced_custom_object(
                    **TEKTON, namespace=ns, plural="pipelineruns", name=pr_name)
            except ApiException as e:
                log(f"Warnung: Status von {pr_name} nicht lesbar (HTTP {e.status})")
                continue
            cond = succeeded_condition(pr)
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
