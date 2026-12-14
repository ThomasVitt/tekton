# Tekton Tasks mit nächtlicher Testsuite

Dieses Repo enthält Tekton Tasks, zu jedem Task eine Test-Pipeline und einen
CronJob, der alle Tests jede Nacht ausführt. ArgoCD synchronisiert alles
zusammen in den Namespace `tekton-tests`.

```
tasks/            Tekton Tasks (build-image, upload-image, delete-image)
tests/            Eine Test-Pipeline pro Task (Label tekton-tests/test=true)
runner/           Nightly-Runner: Script, CronJob, RBAC, Konfiguration
argocd/           ArgoCD Application (einmalig anlegen)
kustomization.yaml  Einstiegspunkt für ArgoCD
secret-example.yaml Vorlage für die Artifactory-Zugangsdaten (nicht im Sync)
```

## Tasks

| Task | Was er tut | Wichtige Parameter |
|---|---|---|
| `build-image` | Baut mit Buildah ein Image auf Basis von `registry.access.redhat.com/ubi10/ubi` und legt es als OCI-Archiv im Workspace `source` ab | `IMAGE`, `CONTAINERFILE`, `BASE_IMAGE` |
| `upload-image` | Lädt das OCI-Archiv mit Skopeo in die Artifactory Docker Registry | `IMAGE` (z. B. `artifactory.example.com/docker-local/app:1.0`) |
| `delete-image` | Löscht einen Tag über die Artifactory REST API | `ARTIFACTORY_URL`, `REPOSITORY_KEY`, `IMAGE_NAME`, `TAG` |

`upload-image` und `delete-image` erwarten einen Workspace `credentials` mit
den Dateien `username` und `password` (Artifactory API-Token), z. B. aus dem
Secret `artifactory-credentials`.

Damit `BASE_IMAGE` wirkt, sollte das Containerfile so beginnen:

```dockerfile
ARG BASE_IMAGE=registry.access.redhat.com/ubi10/ubi:latest
FROM ${BASE_IMAGE}
```

## Tests

Jede Test-Pipeline bereitet ihre Testdaten selbst vor, ruft den Task auf und
prüft das Ergebnis in einem `assert`-Schritt. Ein fehlgeschlagener Assert lässt
den PipelineRun fehlschlagen.

| Test | Prüft |
|---|---|
| `test-build-image` | Build läuft nur auf UBI 10, Digest-Format stimmt, OCI-Archiv enthält das Test-Label |
| `test-upload-image` | Image ist danach in Artifactory mit demselben Digest abrufbar; räumt im `finally` auf |
| `test-delete-image` | Nach dem Löschen ist das Image nicht mehr abrufbar |

Test-Images landen in Artifactory unter `<REPOSITORY>/tekton-tests/...` mit
dem PipelineRun-Namen als Tag und werden am Ende wieder gelöscht.

## Nächtlicher Lauf

Der CronJob `tekton-nightly-tests` startet um 02:00 Uhr (Europe/Berlin)
`runner/run_tests.py`. Das Python-Script nutzt den offiziellen
Kubernetes-Python-Client (`kubernetes`). Das Runner-Image (UBI 10 + Python +
`kubernetes`) baut OpenShift selbst im Namespace über die BuildConfig in
`runner/image.yaml`. Das Script kommt per ConfigMap dazu, Änderungen daran
brauchen also keinen neuen Build. Das Script

1. löscht die PipelineRuns der vorherigen Nacht,
2. startet für jede Pipeline mit Label `tekton-tests/test=true` einen PipelineRun
   (Workspaces: `shared` als frisches PVC, `credentials` aus dem Secret),
3. wartet auf alle Runs und gibt eine Tabelle PASS/FAIL aus,
4. beendet sich mit Exit-Code 1, wenn ein Test fehlschlägt. Der Job ist dann
   als fehlgeschlagen markiert und kann z. B. über die Alerting-Regel
   `KubeJobFailed` gemeldet werden.

Manuell starten:

```bash
oc create job -n tekton-tests --from=cronjob/tekton-nightly-tests manual-$(date +%s)
```

Ergebnis ansehen:

```bash
oc logs -n tekton-tests job/<job-name>
oc get pipelinerun -n tekton-tests -l tekton-tests/suite=nightly
```

## Einrichtung

1. **Konfiguration anpassen:** In `runner/config.yaml` Registry-Host,
   Repository-Key und Artifactory-URL eintragen.
2. **Secret anlegen** (nicht im Klartext ins Repo), siehe `secret-example.yaml`:

   ```bash
   oc create secret generic artifactory-credentials -n tekton-tests \
     --from-literal=username=<user> --from-literal=password=<api-token>
   ```

   Alternativ als SealedSecret ins Repo legen und in
   `runner/kustomization.yaml` aufnehmen.
3. **ArgoCD Application anlegen:**

   ```bash
   oc apply -f argocd/application.yaml
   ```

   Die Application synchronisiert Tasks, Test-Pipelines und Runner nach
   `tekton-tests` und legt den Namespace bei Bedarf an.

Voraussetzungen: OpenShift Pipelines (stellt den ServiceAccount `pipeline` mit
der nötigen SCC für Buildah bereit) und OpenShift GitOps.

## Einen neuen Task hinzufügen

1. `tasks/<name>.yaml` anlegen und in `tasks/kustomization.yaml` eintragen.
2. `tests/test-<name>.yaml` anlegen und in `tests/kustomization.yaml` eintragen.
   Die Test-Pipeline braucht
   - das Label `tekton-tests/test: "true"`,
   - die Parameter `registry`, `repository`, `artifactory-url`
     (auch wenn sie nicht genutzt werden),
   - die Workspaces `shared` und `credentials`.
3. Committen. ArgoCD synchronisiert, und der nächste Nachtlauf nimmt den Test
   automatisch mit.

## Lokal prüfen

```bash
kustomize build .
```

Runner lokal gegen den Cluster laufen lassen (nutzt die kubeconfig von `oc login`):

```bash
pip install kubernetes==31.0.0
NAMESPACE=tekton-tests REGISTRY=artifactory.example.com REPOSITORY=docker-local \
ARTIFACTORY_URL=https://artifactory.example.com/artifactory \
python3 runner/run_tests.py
```
